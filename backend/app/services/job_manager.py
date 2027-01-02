"""Job Manager - Thin orchestrator for the disc processing workflow.

Coordinates between the Sentinel, and the extracted coordinators:
- IdentificationCoordinator: disc scanning, classification, DiscDB/TMDB lookup
- MatchingCoordinator: episode matching, subtitle download, DiscDB assignment
- FinalizationCoordinator: conflict resolution, organization, job completion
- CleanupService: staging cleanup, DiscDB export
- SimulationService: test/debug simulation endpoints
"""

import asyncio
import concurrent.futures
import json
import logging
import shutil
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from app.core.discord_notifier import NotificationEvent
    from app.services.contribution_correction import NewTarget

from sqlalchemy import func, update
from sqlmodel import select

from app.api.websocket import manager as ws_manager
from app.core.analyst import DiscAnalyst
from app.core.backup_paths import (
    alternative_destinations,
    backup_destination,
    has_room_for_backup,
)
from app.core.disc_source import DiscSource, resolve_disc_index
from app.core.episode_codes import parse_episode_code
from app.core.extra_names import extra_name_for, extra_names_by_file
from app.core.extractor import (
    RIP_LOG_HINT,
    STALL_FAILURE_REASON,
    MakeMKVExtractor,
    compute_content_hash,
    describe_staging_contents,
    title_index_from_filename,
)
from app.core.joined_episodes import (
    WHOLE_TITLE_HELP,
    SplitError,
    episode_chapter_groups,
    is_episode_part,
    split_episodes,
)
from app.core.log_context import job_log_context, with_job_log_context
from app.core.media_formats import glob_media, list_video_files
from app.core.movie_films import Film, film_for, has_own_film, listed_films
from app.core.organizer import movie_organizer, organize_movie
from app.core.playlist_obfuscation import DECOYS_MARKER, HOLD_MARKER, makemkv_pick_reason
from app.core.security import sanitize_log_value
from app.core.sentinel import DriveMonitor
from app.database import async_session
from app.models import TERMINAL_JOB_STATES, DiscJob, JobState
from app.models.disc_job import (
    ContentType,
    DiscTitle,
    TitleState,
    start_rip_refusal,
)
from app.services.backup_reconcile import ReconcileOutcome, reconcile_titles
from app.services.cleanup_service import CleanupService
from app.services.event_broadcaster import EventBroadcaster
from app.services.finalization_coordinator import (
    SPLIT_FROM,
    FinalizationCoordinator,
    _library_path_for_job,
    _merge_match_details,
    _movie_conflict_strategy,
    split_review_summary,
)
from app.services.identification_coordinator import (
    NO_TITLE_REVIEW_REASON,
    IdentificationCoordinator,
    next_state_after_identify,
)
from app.services.identity_prompts import BLOCKING_KINDS, ResumeAction
from app.services.import_guard import (
    ImportBlock,
    StagingJobResult,
    classify_staging_path,
    unit_key_for,
)
from app.services.job_state_machine import JobStateMachine
from app.services.manual_identity import arm_store
from app.services.matching_coordinator import (
    EJECTED_RIP_MESSAGE,
    INCOMPLETE_RIP_MESSAGE,
    RIP_FAILURE_ERROR_CODES,
    STRICT_MIN_VOTES,
    STRICT_SCAN_POINTS,
    MatchingCoordinator,
)
from app.services.ripping_helpers import (
    SpeedCalculator,
    build_title_list,
    expected_native_index,
    find_title_output,
    resolve_title_from_filename,
    title_owns_output,
)
from app.services.simulation_service import SimulationService
from app.services.transcription_prewarm import TranscriptionPrewarmer

# Per-disc ContentHash is computable the instant a disc mounts (validated on
# real hardware: +0.00s after mount, 4/4 inserts). The retry exists only for a
# cold disc that is mounted-but-not-yet-readable and is essentially never used.
_DISC_HASH_RETRY_ATTEMPTS = 3
_DISC_HASH_RETRY_DELAY = 0.5  # seconds between attempts

# Upper bound on how long the DEBUG reset endpoint waits for cancelled job
# tasks to unwind before it gives up and proceeds with the delete.
DRAIN_TASKS_TIMEOUT_SECONDS = 10.0

logger = logging.getLogger(__name__)

# match_details keys that describe a PRIOR match attempt's review reason. A fresh
# user assignment supersedes them, so they must be dropped on reassignment (else a
# stale "file_exists" keeps the Inspector badge lit and "forced_review" wrongly
# marks the user's pick non-rematchable).
_REVIEW_REASON_KEYS = ("error", "message", "forced_review")

# Fallback review_reason when a blocking identity prompt is malformed or carries
# no usable reason text (walk-away Phase B). Reuses the staging-import no-title
# literal (shared constant — identification_coordinator owns it); it matches NO
# classifyPromptJob substring, so the job is resolved on the review page (no
# auto-modal) — same UX as that established path.
_FALLBACK_IDENTITY_REVIEW_REASON = NO_TITLE_REVIEW_REASON


def _is_policy_skipped_extra(title: DiscTitle) -> bool:
    """True when extras_policy "skip" discarded this movie extra (#773)."""
    if not (title.is_extra and title.state == TitleState.COMPLETED and title.match_details):
        return False
    try:
        details = json.loads(title.match_details)
    except (json.JSONDecodeError, TypeError):
        return False
    return (
        isinstance(details, dict)
        and details.get("auto_sorted") == "extras"
        and details.get("action") == "skipped"
    )


# A movie disc held under extras_policy "ask" (#773). The movie review page keys
# its notice on the extras in REVIEW, not on this wording.
MOVIE_EXTRAS_REVIEW_REASON = (
    "Bonus tracks found. Keep or discard each extra, then select the feature."
)


def _details(title: DiscTitle) -> dict:
    """A title's match_details as a dict, empty when absent or unreadable."""
    try:
        details = json.loads(title.match_details or "{}")
    except (ValueError, TypeError):
        return {}
    return details if isinstance(details, dict) else {}


# Review reason for a movie held only because "Review every disc before
# organizing" is on (#937); the TV wording lives in check_job_completion.
MOVIE_ALWAYS_REVIEW_REASON = (
    "Manual review is on for every disc. Confirm the feature below, then select it to organize."
)

# Job-level failure wording that carries no diagnostic value on its own. A
# force-advance may replace one of these with the specific reason it knows
# (see _stamp_generic_failure_reason); anything else is left alone. "Cancelled
# by user" is deliberately NOT here: with the #506 race suppressed, only a real
# user action writes it, and a force-advance must never rewrite that record.
_GENERIC_FAILURE_MESSAGES = frozenset({"All titles failed to process", "Ripping failed"})

# User-facing wording for a phase that stopped making progress, keyed by the state
# the job was stuck in. The watchdog formats these with the elapsed ceiling so the
# History entry says why the job stopped instead of blaming the user (#506).
# A disc scan enforces timeout_identifying_seconds itself, checking once a second, and
# then names what MakeMKV was doing. The watchdog waits this much longer, so that it
# only steps in when the scan does not.
SCAN_STALL_GRACE_SECONDS = 5

_STALE_PHASE_FAILURE_MESSAGES = {
    JobState.IDENTIFYING: "Identification stalled — no progress after {timeout}s",
    JobState.RIPPING: "Ripping stalled — no progress after {timeout}s",
    JobState.MATCHING: "Matching stalled — no progress after {timeout}s",
    JobState.ORGANIZING: "Organizing stalled — no progress after {timeout}s",
    JobState.BACKING_UP: "Backup stalled: no progress after {timeout}s",
}


def _strip_review_flags(match_details: str | None) -> str | None:
    """Remove stale review-reason keys from a match_details JSON string.

    Returns the cleaned JSON, ``None`` if nothing meaningful remains, or the
    original value unchanged when it is missing/unparseable.
    """
    if not match_details:
        return match_details
    try:
        parsed = json.loads(match_details)
    except (json.JSONDecodeError, TypeError):
        return match_details
    if not isinstance(parsed, dict):
        return match_details
    cleaned = {k: v for k, v in parsed.items() if k not in _REVIEW_REASON_KEYS}
    return json.dumps(cleaned) if cleaned else None


def _is_auto_rerippable(title: "DiscTitle") -> bool:
    """True if a REVIEW title is a rip failure still eligible for an auto re-rip."""
    if not title.match_details:
        return False
    try:
        details = json.loads(title.match_details)
    except (json.JSONDecodeError, TypeError):
        return False
    if not isinstance(details, dict):
        return False
    return bool(details.get("rerip_eligible")) and details.get("error") in RIP_FAILURE_ERROR_CODES


def _is_rip_failure_review(title: "DiscTitle") -> bool:
    """True if a REVIEW title was parked by a RIP-level failure, not a match failure.

    Unlike ``_is_auto_rerippable`` this does NOT gate on ``rerip_eligible`` —
    a rip failure whose retry cap is exhausted is still a rip failure (the
    identity change can't fix it either way), so ``_rematch_ripped_titles``
    must leave it alone regardless of eligibility.
    """
    if not title.match_details:
        return False
    try:
        details = json.loads(title.match_details)
    except (json.JSONDecodeError, TypeError):
        return False
    if not isinstance(details, dict):
        return False
    return details.get("error") in RIP_FAILURE_ERROR_CODES


# DiscJob.backup_status values. "pending" is written before the copy starts, so
# a backup interrupted by a crash is distinguishable from one never attempted.
BACKUP_PENDING = "pending"
BACKUP_COMPLETED = "completed"
BACKUP_FAILED = "failed"
BACKUP_SKIPPED = "skipped"


class _BackupClaim(NamedTuple):
    """A backup folder and the disc a running copy is putting in it."""

    dest: Path
    content_hash: str | None
    volume_label: str | None


def _is_same_disc(job: DiscJob, other: DiscJob | _BackupClaim) -> bool:
    """Whether two records describe one disc: by fingerprint, else by label."""
    if job.content_hash and other.content_hash:
        return job.content_hash == other.content_hash
    return job.volume_label == other.volume_label


def _has_existing_backup(dest: Path) -> bool:
    """Whether a usable backup already sits at ``dest``.

    Re-inserting a disc that was backed up last month must not cost another
    40 GB, so a non-empty destination is adopted as-is rather than re-copied.
    An unreadable destination answers False: the caller then takes the normal
    route (check space, copy) instead of adopting a directory it cannot read.
    """
    try:
        return dest.is_dir() and any(dest.iterdir())
    except OSError as e:
        logger.warning(f"Could not inspect existing backup at {dest}: {e}")
        return False


# Create domain-specific event broadcaster
event_broadcaster = EventBroadcaster(ws_manager)

# A job that has made no progress for this long "looks stuck" (#718): the dashboard
# then offers Force advance as a primary control. Deliberately far below the
# per-phase watchdog timeouts (10-30 min), which auto-advance on their own; this
# is the point at which a person watching would reasonably start to wonder.
STUCK_AFTER_SECONDS = 180
# Seconds between pushes of the stall signal to connected clients.
STALL_TICK_SECONDS = 10.0
# States the watchdog times; a stall is only meaningful in these.
_STALL_WATCHED_STATES = (
    JobState.IDENTIFYING,
    JobState.BACKING_UP,
    JobState.RIPPING,
    JobState.MATCHING,
    JobState.ORGANIZING,
)

# Create job state machine
state_machine = JobStateMachine(event_broadcaster)


class JobManager:
    """Manages the lifecycle of disc processing jobs.

    Thin orchestrator that delegates to focused coordinators.
    """

    def __init__(self) -> None:
        self._drive_monitor = DriveMonitor()
        self._extractor = MakeMKVExtractor()
        self._analyst = DiscAnalyst()
        self._active_jobs: dict[int, asyncio.Task] = {}
        self._drive_locks: dict[str, asyncio.Lock] = {}
        # Backup folders in use by running copies, by job id. The lock covers
        # choosing a folder and claiming it, so two discs can't pick the same one.
        self._backup_claims: dict[int, _BackupClaim] = {}
        self._backup_claim_lock = asyncio.Lock()
        # Per staging-path lock guarding create_job_from_staging's check->insert,
        # mirroring _drive_locks for the disc path. create_job_from_staging is
        # reachable from the manual import endpoints (POST /api/import/start and
        # POST /api/staging/import) only — /api/simulate/insert-disc-from-staging
        # builds its own job rather than calling it — so concurrent calls for the
        # same path must not both pass the dedup guard.
        self._staging_locks: dict[str, asyncio.Lock] = {}
        self._last_job_created_at: dict[str, float] = {}
        # Discs detected before first-run setup completed (P12): drive → label.
        # In-memory only — the sentinel re-fires "inserted" for discs already in
        # the drive on startup, so a restart mid-setup re-parks them.
        self._parked_discs: dict[str, str] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._timed_cleanup_task: asyncio.Task | None = None
        # Stale-job watchdog: monotonic timestamp of the last progress signal per job.
        self._last_activity: dict[int, float] = {}
        # The phase each job's clock was started in, by a state-machine transition
        # or by the watchdog itself, with the reading it was started at. Code that
        # writes ``job.state`` directly (a re-identify resuming into RIPPING, for
        # one) skips the on_transition reset; a job found in another phase than
        # its clock's gets a fresh one.
        self._activity_state: dict[int, tuple[JobState, float]] = {}
        self._watchdog_task: asyncio.Task | None = None
        # Stall-signal push (#718): last looks_stuck value sent per job.
        self._stall_task: asyncio.Task | None = None
        self._stall_sent: dict[int, bool] = {}
        # Job ids whose in-flight task was cancelled BY US (reconcile_and_advance),
        # mapped to the reason. Cancellation is delivered at the target coroutine's
        # next await, so the entry is what lets its CancelledError handler tell an
        # internal force-advance from a genuine user cancel — and know that the
        # reconcile pass, not the handler, owns the job's final state (#506).
        # Written before the cancel, consumed by the handler, swept in _on_task_done.
        self._cancel_reasons: dict[int, str] = {}
        # Title ids with a live (spawned, not yet finished) match task. Guards
        # _dispatch_title_match against double-spawning a title's match: the
        # QUEUED→MATCHING flip happens only post-semaphore in match_single_file,
        # so "still QUEUED" alone can't distinguish an undispatched title from
        # one whose task is parked waiting for a slot. Entries are removed by
        # the task's done callback (runs on success, failure, and cancel).
        self._inflight_match_dispatch: set[int] = set()
        self._splitting: set[int] = set()
        self._numbering_tasks: set[asyncio.Task] = set()
        # Live match task per title id, so a mid-rip identity correction can
        # cancel a stale match (running under the OLD identity) before
        # re-dispatching the title against the corrected show. Populated in
        # _dispatch_title_match; removed by the task's done callback.
        self._match_tasks: dict[int, asyncio.Task] = {}
        # Title ids whose match task _rematch_ripped_titles is cancelling on
        # purpose — their done-callback must NOT route the cancellation to REVIEW
        # (that detached _handle_match_failure would clobber the fresh re-dispatch).
        # Filled + drained around the cancellation gather in _rematch_ripped_titles.
        self._suppress_match_done: set[int] = set()
        # Detached mid-rip re-match tasks, keyed by job id. NOT in _active_jobs:
        # the live rip task owns that slot (double-rip guard). Held so the task
        # isn't garbage-collected mid-flight, and so tests can await it. Only one
        # runs per job at a time (two would interleave their cancel/reset/dispatch
        # passes over the same titles); a correction that arrives while one is in
        # flight sets _rematch_rerun so the in-flight pass runs once more against
        # the now-latest identity when it finishes (rapid corrections: last wins).
        self._rematch_tasks: dict[int, asyncio.Task] = {}
        self._rematch_rerun: set[int] = set()

        # Create coordinators
        self._cleanup = CleanupService()
        self._matching = MatchingCoordinator(event_broadcaster, state_machine)
        self._finalization = FinalizationCoordinator(event_broadcaster, state_machine)
        self._identification = IdentificationCoordinator(
            self._analyst, self._extractor, event_broadcaster, state_machine
        )
        self._simulation = SimulationService(event_broadcaster, state_machine)
        # Transcript prewarmer: fills the persistent ASR cache while a job sits
        # in review, so the user's eventual re-match is near-instant. It draws
        # chunks through the SAME match semaphore as live matching (acquired
        # per chunk), so real matches always preempt it between chunks.
        self._prewarmer = TranscriptionPrewarmer(
            semaphore_provider=lambda: self._matching._match_semaphore
        )

        # A scan that is still progressing keeps the watchdog from failing its job.
        self._extractor.on_scan_activity = self._note_activity

        # Wire cross-coordinator callbacks
        self._matching.set_callbacks(
            check_job_completion=self._finalization.check_job_completion,
            note_activity=self._note_activity,
        )
        self._identification.set_callbacks(
            get_discdb_mappings=self._matching.get_discdb_mappings,
            set_discdb_mappings=self._matching.set_discdb_mappings,
            start_subtitle_download=self._matching.start_subtitle_download,
            start_subtitle_download_all_seasons=self._matching.start_subtitle_download_all_seasons,
            restart_subtitle_download=self._matching.restart_subtitle_download,
            cancel_subtitle_download=self._matching.cancel_subtitle_download,
            match_single_file=self._matching.match_single_file,
            on_match_task_done=self._matching.on_match_task_done,
            check_job_completion=self._finalization.check_job_completion,
            run_ripping=self._run_ripping,
            run_backup=self._run_backup,
            finalize_disc_job=self._finalization.finalize_disc_job,
            finalize_movie=self._finalize_ripped_movie,
        )
        self._finalization.set_callbacks(
            run_ripping=self._run_ripping,
            start_ripping=self.start_ripping,
            on_task_done=self._on_task_done,
            active_jobs=self._active_jobs,
            match_single_file=self._matching.match_single_file,
            rematch_conflict=self._matching.rematch_conflict,
            rematch_title=self._matching.rematch_single_title,
            note_activity=self._note_activity,
        )
        self._simulation.set_callbacks(
            subtitle_ready=self._matching._subtitle_ready,
            subtitle_tasks=self._matching._subtitle_tasks,
            active_jobs=self._active_jobs,
            on_task_done=self._on_task_done,
            # Mid-rip eject: injected so the simulation service never has to
            # import job_manager, which would close an import cycle.
            ejected_jobs=self._extractor._ejected_jobs,
            cancelled_jobs=self._extractor._cancelled_jobs,
            route_unfinished_after_eject=self._route_unfinished_titles_after_eject,
        )

        # Register terminal job state callbacks
        state_machine.on_terminal_state(self._cleanup.on_job_terminal)
        state_machine.on_terminal_state(self._matching.clear_job_caches)
        state_machine.on_terminal_state(self._finalization.on_terminal_clear_conflicts)
        state_machine.on_terminal_state(self._prewarmer.on_job_terminal)
        # Walk-away Phase C: enqueue a whole-disc layout contribution when a job
        # COMPLETES (FAILED jobs never contribute). Best-effort — a raised enqueue
        # is caught here and never crashes the terminal-state dispatch.
        state_machine.on_terminal_state(self._enqueue_disc_contribution_on_terminal)
        state_machine.on_terminal_state(self._reconcile_backup_on_terminal)
        state_machine.on_terminal_state(self._notify_discord_on_terminal)

        # Reset the watchdog activity clock whenever a job changes phase.
        state_machine.on_transition(self._note_activity_on_transition)
        # Prewarm transcripts whenever a job parks in review. Registering on the
        # state machine is the single chokepoint every review-parking path flows
        # through (finalization's check_job_completion, the ambiguous-movie
        # post-rip review, FILE_EXISTS conflicts, ...) and fires only AFTER the
        # REVIEW_NEEDED transition committed. Pre-rip reviews (e.g. name prompt)
        # also land here, but with no files on disk the task no-ops cheaply.
        state_machine.on_transition(self._start_prewarm_on_review)
        state_machine.on_transition(self._number_later_discs_on_transition)
        # Review-needed Discord ping. Registered on on_transition rather than
        # on_terminal_state because REVIEW_NEEDED is not a terminal state.
        state_machine.on_transition(self._notify_discord_on_review)

    async def start(self) -> None:
        """Start the job manager and begin monitoring drives."""
        self._loop = asyncio.get_event_loop()

        await self._cleanup_stale_jobs()
        await self._restore_discdb_mappings()
        await self._recover_organizing_jobs()

        self._drive_monitor.set_async_callback(
            self._on_drive_event,
            self._loop,
        )
        self._drive_monitor.start()

        from app.services.config_service import ensure_paths_exist, get_config

        config = await get_config()
        await ensure_paths_exist(config)

        # Resolve the effective ASR device ONCE, here, after (optionally) registering the
        # CUDA runtime — every other call site reads this decision via detect_asr_device(),
        # so the badge, the semaphore, and the model loader can't disagree. GPU is used only
        # when the user enabled it AND an NVIDIA GPU is present AND the cuDNN/cuBLAS libs are
        # installed and register cleanly; otherwise we stay on CPU.
        from app.matcher.asr_models import (
            gpu_detected,
            resolve_asr_runtime,
            set_asr_device,
        )
        from app.matcher.cuda_runtime import is_cuda_runtime_installed, register_cuda_runtime

        asr_device = "cpu"
        gpu_fallback = None
        if config.enable_gpu_acceleration and gpu_detected():
            if register_cuda_runtime():
                asr_device = "cuda"
            elif is_cuda_runtime_installed():
                gpu_fallback = "register_failed"
                logger.warning(
                    "GPU acceleration is enabled and the CUDA runtime is installed, but its "
                    "libraries could not be loaded; falling back to CPU."
                )
            else:
                gpu_fallback = "runtime_missing"
                logger.warning(
                    "GPU acceleration is enabled but the CUDA runtime libraries are not "
                    "installed; falling back to CPU. Re-enable GPU in Settings to download them."
                )
        set_asr_device(asr_device, gpu_fallback_reason=gpu_fallback)

        # Initialize matching concurrency limiter from REAL ASR capacity, so the
        # dashboard's MATCHING count can't exceed what can actually be transcribing.
        _asr_runtime = resolve_asr_runtime(asr_device, config.max_concurrent_matches)
        self._matching.init_semaphore(_asr_runtime.workers)

        # Start timed staging cleanup if policy is "after_days"
        if config.staging_cleanup_policy == "after_days":
            self._timed_cleanup_task = asyncio.create_task(
                self._cleanup.run_timed_cleanup(config.staging_path, config.staging_cleanup_days)
            )

        # Start the stale-job watchdog
        if config.watchdog_enabled:
            self._watchdog_task = asyncio.create_task(self._watchdog_loop())
        # The stall signal is independent of the watchdog: it is advisory UI state.
        self._stall_task = asyncio.create_task(self._stall_loop())

        logger.info(
            f"Job manager started (asr_device={_asr_runtime.device}, "
            f"asr_workers={_asr_runtime.workers}, cpu_threads={_asr_runtime.cpu_threads}, "
            f"requested={config.max_concurrent_matches})"
        )

    async def _cleanup_stale_jobs(self) -> None:
        """Mark stale jobs as FAILED on startup.

        ORGANIZING is intentionally excluded: a job interrupted mid-move has its
        files partly in the library and is recoverable. ``_recover_organizing_jobs``
        (run right after this) re-drives those jobs instead of failing them.
        """
        stale_states = [
            JobState.IDENTIFYING,
            JobState.BACKING_UP,
            JobState.RIPPING,
            JobState.MATCHING,
        ]
        async with async_session() as session:
            result = await session.execute(select(DiscJob).where(DiscJob.state.in_(stale_states)))
            stale_jobs = result.scalars().all()

            if not stale_jobs:
                return

            for job in stale_jobs:
                old_state = job.state
                job.state = JobState.FAILED
                job.error_message = f"Server restarted while job was in {old_state.value} state"
                job.identity_prompt_json = None  # answer is moot on a terminal row
                job.updated_at = datetime.now(UTC)
                logger.info(f"Cleaned up stale job {job.id} (was {old_state.value}, now FAILED)")

            await session.commit()
            logger.info(f"Cleaned up {len(stale_jobs)} stale job(s) from previous run")

    async def _restore_discdb_mappings(self) -> None:
        """Restore in-memory DiscDB mappings from database for active jobs."""
        from app.core.discdb_classifier import DiscDbTitleMapping

        active_states = [JobState.REVIEW_NEEDED, JobState.RIPPING, JobState.MATCHING]
        async with async_session() as session:
            result = await session.execute(
                select(DiscJob).where(
                    DiscJob.discdb_mappings_json.is_not(None),
                    DiscJob.state.in_(active_states),
                )
            )
            for job in result.scalars():
                mappings_data = json.loads(job.discdb_mappings_json)
                self._matching.set_discdb_mappings(
                    job.id, [DiscDbTitleMapping(**m) for m in mappings_data]
                )
                logger.info(f"Restored {len(mappings_data)} DiscDB mappings for job {job.id}")

    async def _recover_organizing_jobs(self) -> None:
        """Resume jobs left mid-move in ORGANIZING after a restart.

        ``_cleanup_stale_jobs`` deliberately leaves ORGANIZING jobs alone so this
        can claim them. A TV job re-runs the idempotent ``finalize_disc_job`` (its
        organize loop skips titles that already COMPLETED and re-resolves source
        files), spawned as a background task so a slow NAS move doesn't block
        startup. Movie organizing has no standalone idempotent re-organize entry
        point, so a stranded movie is failed (the prior cleanup behavior).
        """
        async with async_session() as session:
            result = await session.execute(
                select(DiscJob).where(DiscJob.state == JobState.ORGANIZING)
            )
            # Capture (id, content_type) before the session closes.
            jobs = [(j.id, j.content_type) for j in result.scalars()]

        for job_id, content_type in jobs:
            if content_type == ContentType.TV:
                logger.info(
                    f"Recovering job {job_id} stranded in ORGANIZING: re-running finalization"
                )
                task = asyncio.create_task(
                    with_job_log_context(job_id, self._recover_organizing_tv(job_id))
                )
                task.add_done_callback(lambda t, jid=job_id: self._on_task_done(t, jid))
                self._active_jobs[job_id] = task
            else:
                logger.warning(
                    f"Recovering movie job {job_id} stranded in ORGANIZING: no idempotent "
                    "re-organize path; marking FAILED"
                )
                await self._fail_job(
                    job_id, "Server restarted while organizing; please re-run the job"
                )

    async def _recover_organizing_tv(self, job_id: int) -> None:
        """Re-drive an idempotent TV finalization; fail the job if it errors."""
        try:
            await self._finalization.finalize_disc_job(job_id)
        except Exception as e:
            logger.exception(f"Recovery of ORGANIZING job {job_id} failed: {e}")
            await self._fail_job(job_id, f"Organize recovery failed: {e}")

    async def stop(self) -> None:
        """Stop the job manager and clean up."""
        self._drive_monitor.stop()

        if self._watchdog_task:
            self._watchdog_task.cancel()
            try:
                await self._watchdog_task
            except asyncio.CancelledError:
                # Expected: we just cancelled the watchdog loop above.
                pass
            self._watchdog_task = None

        if self._stall_task:
            self._stall_task.cancel()
            try:
                await self._stall_task
            except asyncio.CancelledError:
                # Expected: we just cancelled the stall loop above.
                pass
            self._stall_task = None

        for job_id, task in self._active_jobs.items():
            task.cancel()
            logger.info(f"Cancelled job {job_id}")

        self._active_jobs.clear()

        # Stop any background transcript prewarming.
        self._prewarmer.cancel_all()

        # Drain any MakeMKV subprocesses so none survive shutdown as orphans.
        await self._extractor.shutdown()

        logger.info("Job manager stopped")

    # --- Drive/Staging Event Handlers ---

    async def _on_drive_event(
        self,
        drive_letter: str,
        event: str,
        volume_label: str,
    ) -> None:
        """Handle drive insertion/removal events from the Sentinel.

        Job-creation failures are allowed to propagate: the Sentinel's ``_notify``
        backstop logs them with a traceback, and the direct API caller
        (``/simulate/trigger-real-scan``) still surfaces a 500 rather than a bogus
        success. Swallowing here would hide both.
        """
        # drive_letter and volume_label can be caller/disc-controlled, so sanitize
        # them before logging to prevent CR/LF log forging (py/log-injection).
        safe_drive = sanitize_log_value(drive_letter)
        safe_label = sanitize_log_value(volume_label)
        logger.info(f"Drive event: {safe_drive} {event} (label: {safe_label})")

        if event == "inserted":
            # Create the job before broadcasting so clients see it on first fetch.
            await self._create_job_for_disc(drive_letter, volume_label)
            await event_broadcaster.broadcast_drive_inserted(drive_letter, volume_label)
        elif event == "removed":
            # A parked disc (inserted before setup completed) that gets ejected
            # is simply forgotten — and the dashboard banner cleared.
            if self._parked_discs.pop(drive_letter, None) is not None:
                await event_broadcaster.broadcast_parked_discs(self.parked_discs)
            # A cancellation failure must not suppress the removal broadcast —
            # otherwise clients are stuck believing the disc is still present.
            try:
                await self._cancel_jobs_for_drive(drive_letter)
            except Exception:
                logger.error(f"Failed to cancel jobs for {safe_drive}", exc_info=True)
            await event_broadcaster.broadcast_drive_removed(drive_letter, volume_label)

    # --- First-run setup gate (P12) ---

    @property
    def parked_discs(self) -> list[dict[str, str]]:
        """Discs detected while first-run setup was incomplete (pipeline parked).

        Serialized for the ``parked_discs`` WebSocket broadcast and the
        ``GET /api/parked-discs`` banner seed.
        """
        return [
            {"drive_id": drive, "volume_label": label}
            for drive, label in self._parked_discs.items()
        ]

    async def resume_parked_discs(self) -> None:
        """Start the pipeline for discs parked behind the setup gate.

        Called when the setup wizard completes (``PUT /api/config`` with
        ``setup_complete=true``) so a disc already in the drive starts
        processing without an eject/reinsert. No-op when nothing is parked —
        which is every settings save from an already-configured install.

        Calls ``_create_job_for_disc`` directly rather than replaying through
        ``_on_drive_event``: clients already received the ``drive_event`` when
        the disc was first inserted (and parked), so re-broadcasting it would
        be a duplicate. The new job announces itself via the IDENTIFYING
        ``job_update`` that identification fires immediately.
        """
        if not self._parked_discs:
            return
        parked = dict(self._parked_discs)
        self._parked_discs.clear()
        await event_broadcaster.broadcast_parked_discs(self.parked_discs)
        for drive_letter, volume_label in parked.items():
            try:
                await self._create_job_for_disc(drive_letter, volume_label)
            except Exception:
                # Parity with the sentinel's _notify backstop: log loudly, keep
                # resuming the remaining drives.
                logger.error(
                    f"Failed to resume parked disc in {sanitize_log_value(drive_letter)}",
                    exc_info=True,
                )

    # --- Job Creation ---

    async def _compute_disc_hash(self, drive_letter: str) -> str | None:
        """Best-effort per-disc ContentHash at insert time.

        Retries briefly to cover a disc that is mounted but not yet fully
        readable; real-disc testing showed the hash is ready ~instantly after
        mount, so the retry is rarely exercised. Runs off-thread so the disc
        I/O never blocks the event loop.
        """
        for attempt in range(_DISC_HASH_RETRY_ATTEMPTS):
            content_hash = await asyncio.to_thread(compute_content_hash, drive_letter)
            if content_hash:
                return content_hash
            if attempt < _DISC_HASH_RETRY_ATTEMPTS - 1:
                await asyncio.sleep(_DISC_HASH_RETRY_DELAY)
        return None

    @staticmethod
    def _same_disc(job: DiscJob, volume_label: str, new_hash: str | None) -> bool:
        """True if `job` is the same physical disc as the one just inserted.

        Prefers the per-disc ContentHash (a different hash means a different
        disc). Falls back to volume-label equality when either fingerprint is
        absent — conservative: a same-labelled disc with no readable hash is
        treated as the same disc, so we never spawn a duplicate job.
        """
        if new_hash and job.content_hash:
            return job.content_hash == new_hash
        return job.volume_label == volume_label

    @staticmethod
    def _holds_disc_in_drive(job: DiscJob) -> bool:
        """True if this job really has a disc loaded in a drive.

        Deliberately asks the SOURCE, not the state. ``source_spec`` is pointed
        at the copy by the same ``_record_backup_status`` call that precedes
        ``_release_drive``, so "reads a copy" and "the tray is already open" are
        the same fact, and reading the source gets the answer right in every
        state rather than in most of them.

        An earlier version special-cased RIPPING and returned True for anything
        else. That was wrong for the tail of ``_run_backup``: between the drive
        release and ``_enter_ripping`` the job is still BACKING_UP with its
        source already pointing at the copy, and re-scanning a full disc backup
        is minutes, not instants. During that window a job with no disc reported
        holding one, so an eject would cancel a backup that had actually
        succeeded, and a genuinely new disc in the now-empty drive was refused.

        An unresolvable source (a row with neither ``source_spec`` nor a usable
        ``drive_id``) is treated as holding the drive: refusing a second job is
        the safe side of that guess.
        """
        try:
            return DiscSource.from_job(job).is_physical
        except ValueError:
            return True

    async def _create_job_for_disc(self, drive_letter: str, volume_label: str) -> None:
        """Create a new job when a disc is inserted."""
        from app.services.config_service import get_config as get_db_config

        db_config = await get_db_config()

        # First-run setup gate (P12): until the wizard is completed, never start
        # the identify/rip pipeline — staging/library paths, the MakeMKV license,
        # and the TMDB token are all unconfirmed defaults. Park the disc instead;
        # completing setup replays the insert via resume_parked_discs(), so no
        # eject/reinsert is needed. Placed before the drive lock and the disc
        # fingerprint probe so an unconfigured install does zero extra disc I/O.
        # Cost: configured installs now pay one config read per disc insert —
        # negligible at physical-disc frequency (the body needed the config for
        # the staging path anyway; it's fetched once here and reused below).
        if not db_config.setup_complete:
            self._parked_discs[drive_letter] = volume_label
            logger.info(
                f"Setup not complete; parking disc in {sanitize_log_value(drive_letter)} "
                f"(label: {sanitize_log_value(volume_label)}) instead of starting the pipeline"
            )
            await event_broadcaster.broadcast_parked_discs(self.parked_discs)
            return

        if drive_letter not in self._drive_locks:
            self._drive_locks[drive_letter] = asyncio.Lock()

        async with self._drive_locks[drive_letter]:
            # Fingerprint the inserted disc so dedup can tell two same-labelled
            # discs apart (e.g. season Disc 1 vs Disc 2 both 'BREAKINGBADS2').
            # The probe runs off-thread; its brief retry wait (~1s worst case for
            # a cold disc) happens under the per-drive lock, but the only thing
            # that contends that lock is the insert sentinel — and the sentinel is
            # what triggered this call, so nothing else is waiting on it here.
            new_hash = await self._compute_disc_hash(drive_letter)
            # Feature C: a reinsert of the SAME disc (hash match) with re-rippable
            # titles re-rips just those titles instead of spawning a new job.
            rerip = await self._find_rerip_job(new_hash)
            if rerip is not None:
                rerip_job_id, rerip_title_ids = rerip
                logger.info(
                    f"Disc reinserted (hash match) for job {rerip_job_id}; re-ripping "
                    f"{len(rerip_title_ids)} failed title(s) instead of creating a new job."
                )
                task = asyncio.create_task(
                    with_job_log_context(
                        rerip_job_id, self.rerip_titles(rerip_job_id, rerip_title_ids)
                    )
                )
                task.add_done_callback(lambda t, jid=rerip_job_id: self._on_task_done(t, jid))
                self._active_jobs[rerip_job_id] = task
                return
            async with async_session() as session:
                # Disc-required jobs (the disc is physically in the drive) always
                # block a new job. Ripping EJECTS the disc + calls notify_ejected()
                # *before* the RIPPING->MATCHING transition, so MATCHING/ORGANIZING
                # jobs no longer hold the drive — a genuinely new disc must be allowed
                # through. We still block a MATCHING/ORGANIZING job whose volume_label
                # matches the inserted disc: that's the SAME disc lingering after a
                # reported-but-incomplete eject, and a new job for it would duplicate
                # the in-flight one. (COMPLETED/FAILED/REVIEW_NEEDED are absent here,
                # so they stay non-blocking, as before.)
                disc_required_states = (
                    JobState.IDLE,
                    JobState.IDENTIFYING,
                    JobState.BACKING_UP,
                    JobState.RIPPING,
                )
                post_eject_states = (JobState.MATCHING, JobState.ORGANIZING)

                result = await session.execute(
                    select(DiscJob).where(
                        DiscJob.drive_id == drive_letter,
                        DiscJob.state.in_(disc_required_states + post_eject_states),
                    )
                )
                # .all() (not scalar_one_or_none): an old MATCHING job and a new
                # RIPPING job can now legitimately coexist on one drive.
                active_jobs = result.scalars().all()

                # A RIPPING job reading from a backup copy is in disc_required_states
                # but no longer holds the disc: the drive was released when the copy
                # finished, which is the whole point of the backup phase. It is
                # therefore treated exactly like a post-eject job, so a re-insert of
                # the SAME disc still resolves to it instead of spawning a duplicate,
                # while a genuinely new disc gets through.
                blocking_job = next(
                    (
                        j
                        for j in active_jobs
                        if (j.state in disc_required_states and self._holds_disc_in_drive(j))
                        or (
                            (j.state in post_eject_states or not self._holds_disc_in_drive(j))
                            and self._same_disc(j, volume_label, new_hash)
                        )
                    ),
                    None,
                )
                if blocking_job is not None:
                    logger.info(
                        f"Job {blocking_job.id} already occupies drive "
                        f"{sanitize_log_value(drive_letter)} (state={blocking_job.state.value}); "
                        f"skipping new job for label={sanitize_log_value(volume_label)}"
                    )
                    return

                # None, not 0, for a drive with no job yet: the monotonic clock
                # counts from boot, so 0 reads as "just now" for the first 15s.
                last_created = self._last_job_created_at.get(drive_letter)
                if last_created is not None and time.monotonic() - last_created < 15:
                    logger.info(
                        f"Skipping job creation for {drive_letter}: "
                        f"cooldown ({time.monotonic() - last_created:.0f}s since last)"
                    )
                    return

                job = DiscJob(
                    drive_id=drive_letter,
                    volume_label=volume_label,
                    state=JobState.IDENTIFYING,
                    content_hash=new_hash,
                )

                session.add(job)
                # The staging directory carries the job id, assigned by this flush.
                # A timestamp alone is per-second: two mounted ISOs announced at
                # startup both got the same directory, and each job then matched
                # and filed the other disc's rips (#768). The per-drive lock and
                # cooldown above cannot help, because the two discs are in
                # different drives.
                await session.flush()
                job.staging_path = str(
                    Path(db_config.staging_path).expanduser()
                    / f"job_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{job.id}"
                )
                await session.commit()
                await session.refresh(job)

                logger.info(f"Created job {job.id} for disc in {drive_letter}")

                # Walk-away manual path: if this drive was armed, the user's
                # asserted identity travels with the identify task instead of
                # being stamped on the row here, so IdentificationCoordinator
                # stays the single owner of identity fields. One-shot: consumed
                # even if the scan later fails, since the disc did go in.
                armed = arm_store.consume(drive_letter)
                if armed is not None:
                    logger.info(
                        f"Job {job.id}: adopting armed manual identity "
                        f"'{sanitize_log_value(armed.title)}' "
                        f"({sanitize_log_value(armed.content_type)})"
                    )
                    await ws_manager.broadcast_drive_armed(drive_letter, None)

                task = asyncio.create_task(
                    with_job_log_context(
                        job.id,
                        self._identification.identify_disc(job.id, manual_identity=armed),
                    )
                )
                task.add_done_callback(lambda t, jid=job.id: self._on_task_done(t, jid))
                self._active_jobs[job.id] = task
                # Stamp the cooldown only after the task is scheduled, so a failure
                # to spawn it doesn't silently block retries for the next 15s.
                self._last_job_created_at[drive_letter] = time.monotonic()

    async def _find_rerip_job(self, new_hash: str | None) -> tuple[int, list[int]] | None:
        """Find a REVIEW_NEEDED job for this disc with auto-re-rippable titles.

        Returns ``(job_id, [title_id])`` when the inserted disc's ContentHash
        matches a settled job holding rip-failed titles still eligible for an
        automatic re-rip; ``None`` for a different/unfingerprintable disc, a job
        still actively matching, or no eligible titles (Feature C).
        """
        if not new_hash:
            return None
        async with async_session() as session:
            result = await session.execute(
                select(DiscJob).where(
                    DiscJob.content_hash == new_hash,
                    DiscJob.state == JobState.REVIEW_NEEDED,
                )
            )
            jobs = sorted(result.scalars().all(), key=lambda j: j.id, reverse=True)
            for job in jobs:
                titles_res = await session.execute(
                    select(DiscTitle).where(
                        DiscTitle.job_id == job.id,
                        DiscTitle.state == TitleState.REVIEW,
                    )
                )
                eligible = [t.id for t in titles_res.scalars().all() if _is_auto_rerippable(t)]
                if eligible:
                    return job.id, eligible
        return None

    async def create_job_from_staging(
        self,
        staging_path: str,
        volume_label: str = "",
        content_type: str = "unknown",
        detected_title: str | None = None,
        detected_season: int | None = None,
        destination_mode: str = "library",
        drive_id: str = "staging",
        import_manifest: dict | None = None,
        force: bool = False,
        source_spec: str | None = None,
        tmdb_id: int | None = None,
        tmdb_name: str | None = None,
        tmdb_year: int | None = None,
        classification_source: str | None = None,
    ) -> StagingJobResult:
        """Create a job from pre-ripped MKV files in a staging directory.

        Returns a StagingJobResult: either a created job id, or the block tier and
        the ids of the jobs responsible for it. ``force`` suppresses the soft
        (ALREADY_IMPORTED) tier only and can never suppress the hard one.

        ``source_spec`` marks the job as reading from a disc image (a MakeMKV
        backup folder or an ISO) rather than from ready-made MKVs. That flips
        which identification runs: the ordinary import shortcut
        (``identify_from_staging``) exists precisely because the files already
        exist, so it probes them and hands straight on to matching. A disc image
        has no MKVs yet, so it takes ``identify_disc`` and the full scan,
        identify, rip, match, organize pipeline instead. A job with no
        ``source_spec`` is unaffected.

        ``tmdb_id``/``tmdb_name``/``tmdb_year`` pre-fill an identity that is
        already settled (a retry of a failed job), which identification keeps
        instead of re-deriving it from the label (#957). ``classification_source``
        carries how that identity was reached; a manual correction keeps the
        user's title through identification (#970).
        """
        staging_dir = Path(staging_path)

        if not volume_label:
            volume_label = staging_dir.name.upper().replace(" ", "_")

        # ``source_spec`` is where MakeMKV reads FROM; ``staging_path`` is where
        # the extracted MKVs are written TO. For a disc image those are two
        # different places, so the image gets a staging directory of its own,
        # derived exactly the way a disc job's is. Conflating them wrote the
        # rip's MKVs into the user's preservation copy next to BDMV/, and for an
        # .iso the path is a FILE, so the rip's mkdir(parents=True) raised
        # FileExistsError and killed the job right after the scan.
        #
        # Ownership still keys on the image path, not on this new directory:
        # that is what ``unit_key_for`` hashes and what the user picked. See
        # classify_staging_path, which matches ``source_spec`` for exactly this.
        dedup_path = str(staging_dir)
        if source_spec:
            from app.services.config_service import get_config as get_db_config

            db_config = await get_db_config()
            # The timestamp alone is not unique here: one /api/import/start call
            # can create several image jobs within the same second.
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            staging_dir = (
                Path(db_config.staging_path).expanduser()
                / f"image_{stamp}_{unit_key_for(dedup_path)[:8]}"
            )

        # Hold a per-path lock across the dedup check and insert so two concurrent
        # callers (e.g. two API calls) for the same path can't both pass the guard
        # and insert duplicate jobs, mirroring _drive_locks on the disc path.
        # Widened slightly by this dedup change: retries of a path with only FAILED
        # rows now reach the check->insert that the guard used to short.
        if dedup_path not in self._staging_locks:
            self._staging_locks[dedup_path] = asyncio.Lock()

        async with self._staging_locks[dedup_path]:
            async with async_session() as session:
                # Guard: a staging path is OWNED by an in-flight job and merely
                # RECORDED by a finished one. See app/services/import_guard.py for
                # why this is not the old `state != FAILED` rule, and why it is not
                # a copy of the disc-side guard either.
                block, blocking_ids = await classify_staging_path(session, dedup_path)
                forced = force and block is ImportBlock.ALREADY_IMPORTED
                safe_path = dedup_path.replace("\n", "").replace("\r", "")
                if block is not None and not forced:
                    logger.info(
                        "Import blocked for staging path %s (%s, blocking jobs %s)",
                        safe_path,
                        block.value,
                        blocking_ids,
                    )
                    return StagingJobResult(block=block, blocking_job_ids=tuple(blocking_ids))
                if forced:
                    logger.info(
                        "Import forced over completed job(s) %s for staging path %s",
                        blocking_ids,
                        safe_path,
                    )

                job = DiscJob(
                    drive_id=drive_id,
                    volume_label=volume_label,
                    staging_path=str(staging_dir),
                    state=JobState.IDENTIFYING,
                    destination_mode=destination_mode,
                    source_spec=source_spec,
                )

                if content_type in ("tv", "movie"):
                    job.content_type = ContentType(content_type)
                if detected_title:
                    job.detected_title = detected_title
                if detected_season is not None:
                    job.detected_season = detected_season
                if tmdb_id is not None:
                    job.tmdb_id = tmdb_id
                    job.tmdb_name = tmdb_name
                    job.tmdb_year = tmdb_year
                if classification_source:
                    job.classification_source = classification_source
                if import_manifest is not None:
                    job.import_manifest_json = json.dumps(import_manifest)

                session.add(job)
                await session.commit()
                await session.refresh(job)

                job_id = job.id
                safe_created_path = str(staging_path).replace("\n", "").replace("\r", "")
                safe_label = str(volume_label).replace("\n", "").replace("\r", "")
                # destination_mode is user-supplied via POST /api/import/start; strip
                # CR/LF so it can't forge log lines (matches safe_created_path/safe_label).
                safe_dest = str(destination_mode).replace("\n", "").replace("\r", "")
                logger.info(
                    "Created %s job %s from %s (label: %s, destination: %s)",
                    "import" if drive_id == "import" else "staging",
                    job_id,
                    safe_created_path,
                    safe_label,
                    safe_dest,
                )

        await event_broadcaster.broadcast_drive_inserted(drive_id, volume_label)

        # A disc image is scanned and extracted like any other disc; only a
        # folder of finished MKVs may take the shortcut past ripping.
        identification = (
            self._identification.identify_disc(job_id)
            if source_spec
            else self._identification.identify_from_staging(job_id)
        )
        task = asyncio.create_task(with_job_log_context(job_id, identification))
        task.add_done_callback(lambda t, jid=job_id: self._on_task_done(t, jid))
        self._active_jobs[job_id] = task

        return StagingJobResult(job_id=job_id)

    # --- Public API (delegated to coordinators) ---

    async def set_name_and_resume(
        self,
        job_id: int,
        name: str,
        content_type_str: str,
        season: int | None = None,
        all_seasons: bool = False,
    ) -> None:
        """Set a user-provided name for an unlabeled disc and resume the pipeline.

        The coordinator decides the ``resume_action`` (see
        ``IdentificationCoordinator.set_name_and_resume``); this wrapper spawns
        a rip task ONLY for ``"start_rip"`` — a mid-rip or post-rip answer must
        never start a second rip (the double-rip hazard, walk-away B5).
        """
        # The real pipeline owns the ASR from here; it reuses whatever the
        # prewarmer already cached. cancel_for_job prevents future chunks;
        # the in-flight thread still finishes its current chunk (~60 s).
        self._prewarmer.cancel_for_job(job_id)
        result = await self._identification.set_name_and_resume(
            job_id, name, content_type_str, season, all_seasons=all_seasons
        )
        await self._apply_identity_resume_action(job_id, result["resume_action"])

    async def re_identify_job(
        self,
        job_id: int,
        title: str,
        content_type_str: str,
        season: int | None = None,
        tmdb_id: int | None = None,
        all_seasons: bool = False,
    ) -> None:
        """Re-identify a job with user-corrected metadata.

        Same resume contract as :meth:`set_name_and_resume`: the coordinator
        returns a ``resume_action``; only ``"start_rip"`` and ``"start_backup"``
        spawn a rip task (they are the same pre-rip resume, split by whether
        backup_before_rip is on).
        """
        # A real match (or re-rip) starts now — stop background prewarming.
        # cancel_for_job prevents future chunks; the in-flight thread still
        # finishes its current chunk (~60 s).
        self._prewarmer.cancel_for_job(job_id)
        result = await self._identification.re_identify(
            job_id, title, content_type_str, season, tmdb_id, all_seasons=all_seasons
        )
        await self._apply_identity_resume_action(job_id, result["resume_action"])

    async def _apply_identity_resume_action(self, job_id: int, action: ResumeAction) -> None:
        """Run the JobManager side of an identity answer (walk-away B5).

        ``"start_rip"``/``"start_backup"``/``"rerun_matching"``/``"resolve_movie"`` spawn a
        background task registered in ``_active_jobs``. ``"dispatch_matches"``
        and ``"release_movie_titles"`` act inline on already-running work — a
        mid-rip answer leaves the live rip task as the registered owner, so no
        task is spawned (spawning ``_run_ripping`` here is the double-rip
        hazard the coordinator contract exists to prevent). ``"rematch_ripped"``
        spawns a DETACHED task tracked in ``_rematch_tasks`` (NOT
        ``_active_jobs`` — same double-rip guard, but detached because the
        cancellation await inside it can take minutes; see
        ``_rematch_ripped_titles``).
        """
        if action == "dispatch_matches":
            dispatched = await self.dispatch_pending_matches(job_id)
            if dispatched == 0:
                # Post-rip resume (REVIEW_NEEDED → MATCHING) with nothing left
                # to dispatch (e.g. every title already terminal/REVIEW): run
                # the completion check so the job doesn't strand in MATCHING.
                # Mid-rip (still RIPPING) zero-dispatch is normal — titles are
                # dispatched as they rip now that the prompt is cleared.
                async with async_session() as session:
                    job = await session.get(DiscJob, job_id)
                    if job and job.state == JobState.MATCHING:
                        await self._finalization.check_job_completion(session, job_id)
            return
        if action == "await_playlist_pick":
            return  # Still held before its rip: the review page starts it (#1009).
        if action == "release_movie_titles":
            await self._release_parked_movie_titles(job_id)
            return
        if action == "rematch_ripped":
            # Mid-rip identity CHANGE: re-match already-ripped titles. Runs
            # DETACHED because it awaits cancellation of in-flight match tasks,
            # and a match parked in asyncio.to_thread(ASR) only unwinds when that
            # thread returns (minutes) — awaiting inline would hang the answer
            # request. Deliberately NOT registered in _active_jobs: the live rip
            # task owns that slot (the double-rip guard), and this spawns no rip.
            existing = self._rematch_tasks.get(job_id)
            if existing is not None and not existing.done():
                # A re-match for this job is already in flight (its ASR-cancel
                # await can run for a while, e.g. a rapid double-answer). Don't
                # start a second concurrent pass — the two would interleave their
                # cancel/reset/dispatch over the same titles. Flag a rerun so the
                # in-flight pass runs once more against the now-latest committed
                # identity when it finishes (successive corrections: last wins).
                self._rematch_rerun.add(job_id)
                logger.info(
                    f"Job {sanitize_log_value(job_id)}: re-match already in flight — "
                    f"coalescing; will re-run once against the latest identity"
                )
                return
            self._spawn_rematch(job_id)
            return
        if action == "rerun_matching":
            # Not via rerun_matching(): re-identify has already restarted subtitles.
            await self._reset_rematch_state(job_id)

        coro_factory = {
            "start_rip": self._run_ripping,
            # Same pre-rip resume as "start_rip", but the disc gets copied
            # first. The coordinator decides which by the same routing every
            # other hand-off uses, so a name prompt answered with
            # backup_before_rip on cannot silently skip the backup.
            "start_backup": self._run_backup,
            "rerun_matching": self._rerun_matching,
            "resolve_movie": self._resume_movie_post_rip,
        }.get(action)
        if coro_factory is None:
            raise ValueError(f"Unknown identity resume action: {action!r}")
        task = asyncio.create_task(with_job_log_context(job_id, coro_factory(job_id)))
        task.add_done_callback(lambda t, jid=job_id: self._on_task_done(t, jid))
        self._active_jobs[job_id] = task

    def _spawn_rematch(self, job_id: int) -> None:
        """Spawn the detached mid-rip re-match task and register it for the job."""
        task = asyncio.create_task(
            with_job_log_context(job_id, self._rematch_ripped_titles(job_id))
        )
        self._rematch_tasks[job_id] = task
        task.add_done_callback(lambda t, jid=job_id: self._on_rematch_task_done(t, jid))

    def _on_rematch_task_done(self, task: asyncio.Task, job_id: int) -> None:
        """Clear the detached re-match task, surface any failure, and run a
        coalesced rerun if a correction arrived while this pass was in flight.

        Deliberately does NOT reuse _on_task_done: that sweeps _cancel_reasons,
        which belongs to the live rip task, not to this detached helper.
        """
        if self._rematch_tasks.get(job_id) is task:
            self._rematch_tasks.pop(job_id, None)
        if task.cancelled():
            self._rematch_rerun.discard(job_id)
            return
        if exc := task.exception():
            logger.error(
                f"Job {sanitize_log_value(job_id)}: mid-rip re-match task failed: {exc}",
                exc_info=(type(exc), exc, exc.__traceback__),
            )
        # A correction landed while this pass ran (coalesced in
        # _apply_identity_resume_action) — run once more so every ripped title
        # reflects the latest committed identity.
        if job_id in self._rematch_rerun:
            self._rematch_rerun.discard(job_id)
            self._spawn_rematch(job_id)

    async def _release_parked_movie_titles(self, job_id: int) -> None:
        """Flip identity-parked QUEUED titles to MATCHED after a mid-rip non-TV answer.

        Mirrors the non-TV branch of ``_on_title_ripped``: movies skip episode
        matching, so titles the identity gate parked in QUEUED become MATCHED
        the moment the answer resolves the job to a movie. The still-running
        rip's movie tail (``_finalize_ripped_movie``) completes them at rip end.
        """
        released: list[int] = []
        async with async_session() as session:
            result = await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id))
            for t in result.scalars().all():
                if t.state == TitleState.QUEUED:
                    t.state = TitleState.MATCHED
                    session.add(t)
                    released.append(t.id)
            await session.commit()
        for title_id in released:
            await ws_manager.broadcast_title_update(job_id, title_id, TitleState.MATCHED.value)
        if released:
            logger.info(
                f"Job {sanitize_log_value(job_id)}: released {len(released)} "
                f"identity-parked title(s) to MATCHED (movie answer)"
            )

    async def _resume_movie_post_rip(self, job_id: int) -> None:
        """Finish a ripped job that an identity answer just resolved to a movie.

        Walk-away B5: reuses the rip-end movie tail (TheDiscDB MainMovie /
        feature-vs-extras resolution, then organize + complete) instead of the
        TV ``_rerun_matching`` path, which would episode-match a movie.
        """
        try:
            async with async_session() as session:
                job = await session.get(DiscJob, job_id)
                if not job or not job.staging_path:
                    return
                output_dir = Path(job.staging_path)
                volume_label = job.volume_label
                detected_title = job.detected_title
            # Recover strays exactly like the rip-end flow; with the prompt
            # cleared and a non-TV content type, recovered titles go MATCHED.
            await self.reconcile_stuck_titles(job_id)
            await self._finalize_ripped_movie(job_id, output_dir, volume_label, detected_title)
        except Exception as e:
            logger.exception(f"Error resuming movie job {sanitize_log_value(job_id)} post-rip")
            await self._fail_job(job_id, str(e))

    async def _rerun_matching(
        self, job_id: int, source_preference: str | None = None, *, keep_parts: bool = False
    ) -> None:
        """Re-run episode matching for already-ripped titles.

        ``keep_parts`` leaves split episodes that have a number as they are.
        """
        from app.services.config_service import get_config

        # The real match owns the GPU now; it reuses what the prewarmer cached.
        # cancel_for_job prevents future chunks; the in-flight thread still
        # finishes its current chunk (~60 s).
        self._prewarmer.cancel_for_job(job_id)
        config = await get_config()
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job or not job.staging_path:
                return

            titles_result = await session.execute(
                select(DiscTitle).where(
                    DiscTitle.job_id == job_id,
                    DiscTitle.is_selected == True,  # noqa: E712
                )
            )
            disc_titles = titles_result.scalars().all()

            staging = Path(job.staging_path)

            if source_preference == "discdb":
                # Restore all titles from stored DiscDB match details
                for title in disc_titles:
                    if title.discdb_match_details:
                        details = json.loads(title.discdb_match_details)
                        title.match_details = title.discdb_match_details
                        title.match_source = "discdb"
                        title.match_confidence = 0.99
                        # Restore episode code from stored details
                        if "matched_episode" in details:
                            title.matched_episode = details["matched_episode"]
                        title.state = TitleState.MATCHED
                        session.add(title)
                await session.commit()
                rematched_count = len(disc_titles)
            else:
                rematchable: list[tuple[DiscTitle, Path]] = []
                left_as_filed: list[str] = []
                failed: list[DiscTitle] = []
                for title in disc_titles:
                    file_path = None
                    if title.output_filename:
                        file_path = Path(title.output_filename)
                        if not file_path.exists():
                            file_path = staging / file_path.name
                    if file_path is None or not file_path.exists():
                        # Reset to QUEUED, it would have no match task behind it.
                        logger.warning(
                            f"Job {sanitize_log_value(job_id)}: title "
                            f"{sanitize_log_value(title.id)} not re-matched — no ripped file "
                            f"found (organized_to={sanitize_log_value(title.organized_to)})"
                        )
                        if title.organized_to:
                            left_as_filed.append(title.organized_to)
                        else:
                            title.state = TitleState.FAILED
                            title.matched_episode = None
                            title.match_confidence = 0.0
                            title.match_details = json.dumps(
                                {"reason": "Ripped file missing at re-match"}
                            )
                            session.add(title)
                            failed.append(title)
                        continue
                    if keep_parts and is_episode_part(title) and title.matched_episode:
                        continue
                    # Reset title state for re-matching → QUEUED (enqueued; the
                    # QUEUED→MATCHING flip happens once a match slot is acquired).
                    title.state = TitleState.QUEUED
                    title.matched_episode = None
                    title.match_confidence = 0.0
                    title.match_details = None
                    session.add(title)
                    rematchable.append((title, file_path))

                await session.commit()

                for title in failed:
                    await ws_manager.broadcast_title_update(
                        job_id, title.id, title.state.value, error="Ripped file missing"
                    )
                if left_as_filed:
                    self._finalization.note_left_as_filed(job_id, left_as_filed)

                for title, file_path in rematchable:
                    if job.content_type == ContentType.TV and episode_chapter_groups(title, config):
                        sent = await self._dispatch_title_match(job_id, title.id, file_path)
                        if sent or title.id in self._splitting:
                            continue
                    # match_single_file self-tags the job log context.
                    match_task = asyncio.create_task(
                        self._matching.match_single_file(job_id, title.id, file_path)
                    )
                    match_task.add_done_callback(
                        lambda t, jid=job_id, tid=title.id: self._matching.on_match_task_done(
                            t, jid, tid
                        )
                    )

                if not rematchable:
                    await self._finalization.check_job_completion(session, job_id)
                rematched_count = len(rematchable)

            logger.info(
                f"Job {sanitize_log_value(job_id)}: re-matching {rematched_count} titles "
                f"with corrected metadata"
            )

    async def start_ripping(self, job_id: int) -> None:
        """Start the ripping process for a job."""
        # Read the config BEFORE opening the session. get_config opens one of its
        # own, and this method is called from paths that already hold a session
        # (the review-apply path does), so fetching it inside would be a third
        # concurrent checkout against one SQLite file and leaves the caller's
        # transaction in "prepared" state.
        from app.services.config_service import get_config

        config = await get_config()

        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                raise ValueError(f"Job {job_id} not found")

            if job.state not in (JobState.IDLE, JobState.REVIEW_NEEDED):
                raise ValueError(f"Cannot start job in state: {job.state}")

            # Same guard as POST /api/jobs/{id}/start, so no future caller can
            # re-rip a post-rip review (#710).
            titles = (
                (await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id)))
                .scalars()
                .all()
            )
            refusal = start_rip_refusal(job, titles)
            if refusal:
                raise ValueError(refusal)
            if job.content_type != ContentType.TV and any(
                t.state == TitleState.PENDING and _details(t).get(HOLD_MARKER) for t in titles
            ):
                raise ValueError("Pick the playlist to rip on the review page first.")

            # A resume from review honours backup_before_rip exactly as a
            # fresh identification does; next_state_after_identify is the one
            # place that decision is made.
            next_state = next_state_after_identify(config, job.drive_id)
            job.state = next_state
            job.updated_at = datetime.now(UTC)
            await session.commit()

            coro = (
                self._run_backup(job_id)
                if next_state is JobState.BACKING_UP
                else self._run_ripping(job_id)
            )
            task = asyncio.create_task(with_job_log_context(job_id, coro))
            task.add_done_callback(lambda t, jid=job_id: self._on_task_done(t, jid))
            self._active_jobs[job_id] = task

    async def drain_active_tasks(self) -> int:
        """Cancel every live job task and wait for it to unwind.

        Used by the DEBUG-only ``reset-all-jobs`` endpoint, which deletes every
        ``disc_jobs``/``disc_titles`` row. Deleting those rows while a task
        still holds the corresponding ORM objects makes its next flush emit an
        ``UPDATE ... WHERE id = <deleted>`` that matches zero rows, which
        SQLAlchemy raises as ``StaleDataError``. Worse, until that happens the
        orphan keeps broadcasting job/title updates for a job the client can no
        longer resolve. Stopping the tasks first removes both.

        Covers all three registries that own row-writing tasks: ``_active_jobs``
        (rip/simulation), ``_rematch_tasks`` (detached mid-rip re-match), and
        ``_match_tasks`` (per-title matching). The latter two are deliberately
        NOT in ``_active_jobs`` (see their declarations), so draining only the
        first would leave real matching tasks committing into deleted rows.

        Returns the number of tasks that were live when cancelled.
        ``_active_jobs`` keeps finished tasks around (nothing prunes on
        success), so a plain ``len()`` of the registries would over-report.
        """
        live: list[asyncio.Task] = []

        for job_id, task in list(self._active_jobs.items()):
            if not task.done():
                live.append(task)
                logger.info(f"Cancelled job {sanitize_log_value(job_id)} for reset")
            task.cancel()
        self._active_jobs.clear()

        # Detached mid-rip re-match passes. _on_rematch_task_done treats a
        # cancellation as a no-op, so these need no suppression.
        for task in list(self._rematch_tasks.values()):
            if not task.done():
                live.append(task)
            task.cancel()
        self._rematch_tasks.clear()

        # Per-title match tasks MUST be suppressed before being cancelled:
        # _on_match_dispatch_done hands an unsuppressed cancellation to
        # on_match_task_done, which fires a DETACHED _handle_match_failure that
        # writes the very DiscTitle row the caller is about to delete. Cancelling
        # these naively would recreate the race this method exists to close.
        # Same suppress/cancel/gather/drain shape as _rematch_ripped_titles; the
        # loop has no awaits, so it is atomic on the event loop.
        suppressed: list[int] = []
        for title_id, task in list(self._match_tasks.items()):
            self._suppress_match_done.add(title_id)
            suppressed.append(title_id)
            if not task.done():
                live.append(task)
            task.cancel()
        self._match_tasks.clear()

        try:
            if live:
                # return_exceptions keeps one task's CancelledError (or a failure
                # raised while unwinding) from aborting the drain of the rest. The
                # timeout bounds the endpoint: a coroutine that swallows
                # CancelledError must not be able to hang the caller forever.
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*live, return_exceptions=True),
                        timeout=DRAIN_TASKS_TIMEOUT_SECONDS,
                    )
                except TimeoutError:
                    logger.warning(
                        f"Drain timed out after {DRAIN_TASKS_TIMEOUT_SECONDS}s with "
                        f"{sum(1 for t in live if not t.done())} task(s) still unwinding"
                    )
        finally:
            # Every cancelled task's done-callback has already run (the gather
            # waited for them), so holding the ids past this point would only
            # swallow failures of tasks dispatched later. On the timeout path a
            # straggler can still slip through unsuppressed, but leaking the set
            # forever is the worse trade.
            self._suppress_match_done.difference_update(suppressed)

        return len(live)

    async def cancel_job(self, job_id: int) -> None:
        """Cancel a running job."""
        if job_id in self._active_jobs:
            self._active_jobs[job_id].cancel()
            del self._active_jobs[job_id]

        self._extractor.cancel(job_id)

        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if job and job.state not in TERMINAL_JOB_STATES:
                await state_machine.transition_to_failed(
                    job, session, error_message="Cancelled by user"
                )

    async def _release_drive(
        self,
        job_id: int,
        drive_id: str,
        outcome: str,
        *,
        respect_auto_eject: bool = True,
    ) -> bool:
        """Finished with the drive: eject if configured, re-arm the sentinel, notify.

        The single chokepoint for every "Engram is done with this disc" moment,
        so the notification cannot drift out of sync with the eject.

        The Discord ping fires OUTSIDE the eject branch on purpose: with
        auto-eject off no tray opens, but the disc is still copied and the user
        still wants to know.

        The sentinel is re-armed (``notify_ejected``) ONLY when ``eject_disc``
        actually succeeded. When the tray fails to open, the disc is still
        physically in the drive: resetting ``_drive_states`` to False would
        cause the next two polls to see ``False -> True`` and fire a spurious
        ``inserted`` event for the same disc, spawning duplicate jobs whenever
        the finished job has already reached ``REVIEW_NEEDED``, ``COMPLETED``,
        or ``FAILED`` (#1007). Leaving the sentinel state at True matches
        ``auto_eject_enabled=False``: the disc stays ignored until the user
        removes it by hand (``True -> False``) and inserts the next one.

        Returns whether the tray actually opened.
        """
        # Function-local imports: the eject tests patch app.core.sentinel.eject_disc
        # and rely on the name resolving at call time. Hoisting this to module
        # scope silently defeats every eject stub and opens the physical tray
        # under test.
        from app.core.discord_notifier import RIPPED_EVENT
        from app.core.sentinel import eject_disc
        from app.services.config_service import get_config

        safe_job = sanitize_log_value(job_id)
        safe_drive = sanitize_log_value(drive_id)

        should_eject = True
        if respect_auto_eject:
            config = await get_config()
            should_eject = bool(config and config.auto_eject_enabled)

        ejected = False
        if should_eject:
            try:
                ejected = await asyncio.to_thread(eject_disc, drive_id)
            except (OSError, RuntimeError) as e:
                logger.warning(f"Job {safe_job}: could not eject disc from {safe_drive}: {e}")
            if ejected:
                self._drive_monitor.notify_ejected(drive_id)
            else:
                logger.warning(
                    f"Job {safe_job}: drive {safe_drive} did not open; "
                    f"Engram is finished with it either way and the disc "
                    f"can be removed by hand"
                )

        asyncio.create_task(
            self._send_discord_notification(
                job_id, RIPPED_EVENT, extra_context={"rip_outcome": outcome}
            )
        )
        return ejected

    async def eject_disc_for_job(self, job_id: int) -> dict:
        """Release the disc without cancelling the job.

        RIPPING: terminate MakeMKV and eject. The in-flight ``_run_ripping``
        task sees ``aborted_for_eject`` and performs the salvage itself (finished
        titles continue to matching, unfinished ones route to REVIEW as
        re-rippable), so this method does NOT await it.

        IDENTIFYING: eject and cancel. Nothing was produced to salvage.

        BACKING_UP: eject and cancel, like IDENTIFYING. A copy that stops
        partway produces no MKVs, so there is nothing to salvage and nothing to
        announce; the abandoned ``.partial`` is left on disk for the user to
        judge. This branch exists because a full-disc copy can run for hours and
        a user who wants their disc back must not have to wait it out.

        Any other state: the drive is not held, so raise. So does a RIPPING job
        reading from a backup copy: its disc came out when the copy finished, so
        there is no tray to open and a second "ripped" notification for one disc
        would be wrong.

        The two branches differ on notifications, deliberately: RIPPING routes
        through _release_drive and so sends the "ripped" Discord event with a
        "Stopped early" status, because tracks were actually copied. IDENTIFYING
        sends nothing -- nothing was copied, so "Disc Ripped" would be a lie.
        Do not unify them.

        Returns ``{"ejected": bool, "action": str}``. ``ejected`` is False when
        the tray refused to open (MakeMKV may still hold a handle, or the
        platform has no eject support); the rip is stopped either way, and the
        caller tells the user to eject manually.
        """
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                raise ValueError(f"Job {job_id} not found")
            state = job.state
            drive_id = job.drive_id
            holds_disc = self._holds_disc_in_drive(job)

        if state not in (JobState.IDENTIFYING, JobState.BACKING_UP, JobState.RIPPING):
            raise ValueError(f"Cannot eject a job in state: {state.value}")

        # A rip reading a backup copy, or an imported image, has no disc in the
        # drive. Ejecting would open an empty tray and send a second "ripped"
        # notification for a disc that was already released at the end of its
        # backup, which is the one double-notification path the phase creates.
        if not holds_disc:
            raise ValueError(
                "This job is reading from a disc copy, so its disc was already "
                "released when the copy finished."
            )

        safe_job = sanitize_log_value(job_id)
        safe_drive = sanitize_log_value(drive_id)

        # Stop MakeMKV FIRST so it releases its handle on the drive; a rip in
        # progress is exactly why the tray would otherwise refuse to open.
        #
        # to_thread is required, not cosmetic: eject_abort runs the rip's eject
        # preparer, which globs and stats the staging directory under the rip's
        # filesystem lock (held by the rip thread during its own polls). Calling
        # it inline would block the event loop on contended disc I/O. See
        # eject_abort's docstring.
        if state == JobState.RIPPING:
            await asyncio.to_thread(self._extractor.eject_abort, job_id)

        if state in (JobState.IDENTIFYING, JobState.BACKING_UP):
            from app.core.sentinel import eject_disc

            ejected = False
            try:
                ejected = await asyncio.to_thread(eject_disc, drive_id)
            except (OSError, RuntimeError) as e:
                logger.warning(f"Job {safe_job}: eject of {safe_drive} raised: {e}")
            if ejected:
                self._drive_monitor.notify_ejected(drive_id)
            # cancel_job terminates the registered makemkvcon process, which for
            # BACKING_UP is the copy itself. Its .partial is deliberately left
            # on disk: a partial copy of a failing disc has salvage value, and
            # discarding it is the user's call.
            await self.cancel_job(job_id)
            phase = "identify" if state == JobState.IDENTIFYING else "backup"
            logger.info(f"Job {safe_job}: ejected during {phase}, job cancelled")
            return {"ejected": ejected, "action": "job_cancelled"}

        from app.core.discord_notifier import RIP_OUTCOME_STOPPED_EARLY

        # RIPPING: tracks were produced, so this is a real "done with the disc"
        # moment and gets the ripped notification. IDENTIFYING above does not:
        # nothing was copied, so "Disc Ripped" would be a lie.
        ejected = await self._release_drive(
            job_id,
            drive_id,
            RIP_OUTCOME_STOPPED_EARLY,
            respect_auto_eject=False,
        )
        logger.info(
            f"Job {safe_job}: disc ejected mid-rip; finished titles continue, "
            f"unfinished titles route to review"
        )
        return {"ejected": ejected, "action": "rip_stopped"}

    async def _route_unfinished_titles_after_eject(self, job_id: int) -> None:
        """Park every still-unfinished selected title in REVIEW as re-rippable.

        MUST be called BEFORE reconcile_stuck_titles. That function marks a
        fileless PENDING/RIPPING title FAILED, and because the eject abort
        deletes the truncated in-flight file, an interrupted track and a
        never-started track are both fileless and indistinguishable to it.
        Routing after reconcile would silently produce FAILED, non-re-rippable
        titles instead of the re-rippable REVIEW titles this feature promises.

        route_rip_failure_to_review is itself a no-op for titles outside
        PENDING/RIPPING/QUEUED/MATCHING, so titles that already finished and
        moved on are untouched. Only PENDING/RIPPING are passed here anyway,
        which also makes a second call idempotent: the first call left them in
        REVIEW, so the query below no longer selects them.

        DB state alone is not enough to decide "unfinished". The extractor's
        final completion poll fires title_complete_callback for a title that
        finished just before the abort, and that callback is marshalled onto
        the loop asynchronously, so the row can still read PENDING/RIPPING here
        while a complete .mkv already sits in staging. Routing those would tell
        the user to re-rip a track that ripped perfectly. Check the filesystem
        too and leave anything with real output to the normal completion path.
        """
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            staging = Path(job.staging_path) if job and job.staging_path else None
            result = await session.execute(
                select(DiscTitle).where(
                    DiscTitle.job_id == job_id,
                    DiscTitle.is_selected == True,  # noqa: E712 (SQL expression)
                    DiscTitle.state.in_([TitleState.PENDING, TitleState.RIPPING]),
                )
            )
            unfinished = list(result.scalars().all())

        for title in unfinished:
            if staging is not None and self._has_complete_output(staging, title):
                logger.info(
                    f"Job {sanitize_log_value(job_id)}: title "
                    f"{sanitize_log_value(title.title_index)} finished just before "
                    f"the eject (output present); leaving it to the normal path"
                )
                continue
            logger.info(
                f"Job {sanitize_log_value(job_id)}: title "
                f"{sanitize_log_value(title.title_index)} unfinished at eject "
                f"-> REVIEW (re-rippable)"
            )
            await self._matching.route_rip_failure_to_review(
                job_id, title.id, "rip_ejected", EJECTED_RIP_MESSAGE
            )

    # --- Stale-job watchdog + force-progress engine ---

    def _note_activity(self, job_id: int) -> None:
        """Record that a job made progress just now (watchdog activity clock)."""
        self._last_activity[job_id] = time.monotonic()

    def _note_activity_on_transition(
        self, job_id: int, state: JobState, from_state: JobState
    ) -> None:
        """on_transition observer: reset the clock on phase change, drop it on terminal."""
        if state in (JobState.COMPLETED, JobState.FAILED):
            self._last_activity.pop(job_id, None)
            self._activity_state.pop(job_id, None)
        else:
            started = time.monotonic()
            self._last_activity[job_id] = started
            self._activity_state[job_id] = (state, started)

    def _clock_is_from_another_phase(self, job_id: int, state: JobState) -> bool:
        """Whether the job's clock was started in a phase it has since left.

        True only while the clock still holds the reading that phase started it
        at. Once anything else moves it (progress in the new phase), the clock is
        trusted as before.
        """
        record = self._activity_state.get(job_id)
        if record is None:
            return False
        started_in, started_at = record
        return started_in != state and self._last_activity.get(job_id) == started_at

    def stall_state(
        self, job_id: int, state: JobState, now: float | None = None
    ) -> tuple[int | None, bool]:
        """(seconds since last progress, looks_stuck) for a job, from the watchdog clock.

        ``(None, False)`` when the state is not one the watchdog times (resting or
        terminal) or the clock has no reading yet; no signal is not a stall.
        """
        if state not in _STALL_WATCHED_STATES:
            return None, False
        last = self._last_activity.get(job_id)
        if last is None or self._clock_is_from_another_phase(job_id, state):
            # No reading for this phase yet: the watchdog restarts the clock.
            return None, False
        stalled = max(0, int((now if now is not None else time.monotonic()) - last))
        return stalled, stalled >= STUCK_AFTER_SECONDS

    async def _broadcast_stall_changes(self) -> None:
        """Push stall state for watched jobs; send on change, and keep a stuck
        job's duration fresh. A cleared flag is sent once, then goes quiet."""
        if not self._last_activity and not self._stall_sent:
            return
        async with async_session() as session:
            result = await session.execute(
                select(DiscJob.id, DiscJob.state).where(DiscJob.state.in_(_STALL_WATCHED_STATES))
            )
            rows = result.all()
        now = time.monotonic()
        seen: set[int] = set()
        for job_id, state in rows:
            seen.add(job_id)
            # A MATCHING job with tracks QUEUED/MATCHING is draining the global
            # match queue, not stuck. The watchdog refreshes its clock for that,
            # but only when enabled and on its own cadence, so do it here too.
            if state == JobState.MATCHING and await self._has_pending_match_work(job_id):
                self._last_activity[job_id] = now
            stalled, stuck = self.stall_state(job_id, state, now)
            if stuck or self._stall_sent.get(job_id, False) != stuck:
                await ws_manager.broadcast(
                    {
                        "type": "job_update",
                        "job_id": job_id,
                        "looks_stuck": stuck,
                        "stalled_for_seconds": stalled if stuck else None,
                    }
                )
            self._stall_sent[job_id] = stuck
        # A job that left the watched set (finished, parked in review) drops its
        # flag with its state change; just forget it here.
        for gone in set(self._stall_sent) - seen:
            del self._stall_sent[gone]

    async def _stall_loop(self) -> None:
        """Periodically push the stall signal (#718)."""
        while True:
            await asyncio.sleep(STALL_TICK_SECONDS)
            try:
                await self._broadcast_stall_changes()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"Stall signal tick failed: {e}", exc_info=True)

    def _start_prewarm_on_review(self, job_id: int, state: JobState, from_state: JobState) -> None:
        """on_transition observer: prewarm transcripts when a job parks in review."""
        if state == JobState.REVIEW_NEEDED:
            self._prewarmer.kickoff(job_id)

    def _number_later_discs_on_transition(
        self, job_id: int, state: JobState, from_state: JobState
    ) -> None:
        """on_transition observer: this disc's episodes may place a later disc's."""
        if state in (JobState.REVIEW_NEEDED, JobState.COMPLETED):
            task = asyncio.create_task(self._number_later_discs(job_id))
            self._numbering_tasks.add(task)
            task.add_done_callback(self._numbering_tasks.discard)

    def _notify_discord_on_review(self, job_id: int, state: JobState, from_state: JobState) -> None:
        """on_transition observer: ping Discord when a job parks in review.

        REVIEW_NEEDED is not terminal, so on_terminal_state cannot carry it;
        on_transition is the single chokepoint every review-parking path flows
        through. Same-state re-entry is suppressed (transition() re-broadcasts
        without a real state change), but REVIEW -> IDENTIFYING -> REVIEW does
        re-notify: that is a new question for the user, not a duplicate.
        """
        if state != JobState.REVIEW_NEEDED or from_state == JobState.REVIEW_NEEDED:
            return
        asyncio.create_task(self._send_discord_notification_for_state(job_id, state))

    async def _enqueue_disc_contribution_on_terminal(self, job_id: int, state: JobState) -> None:
        """on_terminal_state hook: enqueue a whole-disc contribution on COMPLETED.

        FAILED jobs do not contribute. Loads the job + its titles in a fresh
        session and hands them to the disc-contribution enqueue. Best-effort: any
        failure is logged and swallowed (the enqueue itself is also defensive), so
        a contribution can never break the terminal-state dispatch or completion.
        """
        if state != JobState.COMPLETED:
            return
        try:
            from app.services.config_service import get_config
            from app.services.disc_contribution_queue import enqueue_disc_contribution

            config = await get_config()
            async with async_session() as session:
                job = await session.get(DiscJob, job_id)
                if job is None:
                    return
                titles = (
                    (await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id)))
                    .scalars()
                    .all()
                )
                await enqueue_disc_contribution(
                    session,
                    job,
                    list(titles),
                    contributions_enabled=config.enable_fingerprint_contributions,
                    pseudonym=config.contribution_pseudonym,
                )
                await session.commit()
        except Exception as e:
            logger.warning(f"Job {job_id}: disc contribution enqueue failed: {e}", exc_info=True)

    async def _reconcile_backup_on_terminal(self, job_id: int, state: JobState) -> None:
        """on_terminal_state hook: re-home a backup named before a correction.

        Runs only on COMPLETED, where extraction is provably finished, because
        until then source_spec points AT the backup folder and renaming it would
        pull the floor out from under the rip (#643).

        Terminal callbacks fire AFTER ``JobStateMachine.transition`` has already
        committed and broadcast, so the ``backup_path``/``source_spec`` written
        here reach no WebSocket client: there is no follow-up ``job_update``.
        That is fine today because the only consumer, HistoryPage's detail
        panel, re-fetches ``GET /api/jobs/{id}/detail`` when it opens rather
        than reading the WS-cached job. A future consumer that reads either
        field off the cached WS object would see the stale pre-correction value
        until a hard refresh, and would need a broadcast added here.
        """
        if state != JobState.COMPLETED:
            return
        try:
            from app.core.backup_paths import reconcile_backup_location
            from app.services.config_service import get_config

            config = await get_config()
            async with async_session() as session:
                job = await session.get(DiscJob, job_id)
                if job is None or job.backup_status != BACKUP_COMPLETED:
                    return
                desired = backup_destination(job, config)
                async with self._backup_claim_lock:
                    if any(
                        claim.dest == desired
                        for claimant, claim in self._backup_claims.items()
                        if claimant != job_id
                    ):
                        # Its copy is still a .partial: moving here would have
                        # it adopt this disc's backup when it finishes.
                        logger.warning(
                            f"Job {sanitize_log_value(job_id)}: not moving its backup to "
                            f"{sanitize_log_value(desired)}: another disc is copying there"
                        )
                        return
                    moved = await asyncio.to_thread(reconcile_backup_location, job, config)
                    if moved is None:
                        return
                    # backup_path and source_spec must move together: source_spec
                    # still carries "file:<old path>" from the backup handoff.
                    job.backup_path = str(moved)
                    if job.source_spec and job.source_spec.startswith("file:"):
                        job.source_spec = f"file:{moved}"
                    session.add(job)
                    await session.commit()
        except Exception as e:
            logger.warning(f"Job {job_id}: backup reconciliation failed: {e}", exc_info=True)

    async def _notify_discord_on_terminal(self, job_id: int, state: JobState) -> None:
        """on_terminal_state hook: schedule a Discord notification and return immediately.

        Fire-and-forget via create_task so a slow or unreachable webhook never
        delays job finalization — the 10s httpx timeout stays off the critical path.
        """
        asyncio.create_task(self._send_discord_notification_for_state(job_id, state))

    async def _send_discord_notification_for_state(self, job_id: int, state: JobState) -> None:
        """Resolve a JobState to its NotificationEvent and send.

        Kept separate from _send_discord_notification because the ripped event
        has no JobState to resolve from: it is a hardware milestone, not a
        state. Both state-driven hooks funnel through here.
        """
        from app.core.discord_notifier import EVENTS

        event = EVENTS.get(state)
        if event is None:
            logger.warning(
                f"Job {job_id}: Discord notification requested for non-notifiable state {state}"
            )
            return
        await self._send_discord_notification(job_id, event)

    async def _send_discord_notification(
        self,
        job_id: int,
        event: "NotificationEvent",
        *,
        extra_context: dict[str, str] | None = None,
    ) -> None:
        """Send the Discord notification for one job event.

        Single path for completed, failed, review and ripped. Runs as a
        background task; all errors are swallowed so a slow or unreachable
        webhook can never affect the pipeline.

        ``extra_context`` supplies template vars the DiscJob row cannot provide.
        Today that is ``rip_outcome``, which is known only at the eject site.
        """
        try:
            from app.core.discord_notifier import (
                DEFAULT_TEMPLATES,
                build_dashboard_link,
                build_embed,
                build_template_context,
                notify_discord,
                render_discord_template,
            )
            from app.core.tmdb_poster import resolve_poster_url
            from app.services.config_service import get_config

            config = await get_config()
            if not config.discord_webhook_url:
                return

            # `is False` rather than falsy: a NULL column left by an out-of-band
            # schema change must read as enabled, never as "user muted this".
            toggles = {
                "completed": config.discord_notify_completed,
                "failed": config.discord_notify_failed,
                "review": config.discord_notify_review,
            }
            if toggles.get(event.key) is False:
                return
            # Opt-in event: only an explicit True enables it, so a NULL or a
            # missing column reads as off rather than as on.
            if event.key == "ripped" and config.discord_notify_ripped is not True:
                return

            async with async_session() as session:
                job = await session.get(DiscJob, job_id)
                result = await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id))
                titles = list(result.scalars().all())

            templates = {
                "completed": config.discord_template_completed,
                "failed": config.discord_template_failed,
                "review": config.discord_template_review,
                "ripped": config.discord_template_ripped,
            }
            template = templates.get(event.key) or DEFAULT_TEMPLATES[event.key]

            context = build_template_context(job, job_id, titles)
            if extra_context:
                context.update(extra_context)
            description = render_discord_template(template, context)

            outcome = (extra_context or {}).get("rip_outcome", "")
            poster_url = await resolve_poster_url(job) if job else None
            link_url = build_dashboard_link(config.dashboard_base_url, job_id)
            content = config.discord_mention_review if event.key == "review" else ""

            embed = build_embed(
                job,
                titles,
                event,
                description,
                poster_url=poster_url,
                link_url=link_url,
                rip_outcome=outcome,
            )
            await notify_discord(config.discord_webhook_url, job_id, embed, content=content or "")
        except Exception as e:
            logger.warning(f"Job {job_id}: Discord notification failed: {e}", exc_info=True)

    @staticmethod
    def _has_complete_output(output_dir: Path, title: DiscTitle) -> bool:
        """Whether a non-empty output file for this title exists in staging.

        Used by the one-pass rip fallback to tell which selected titles a single
        'all' invocation actually produced (vs. ones it never reached after a
        stall), so only the truly-missing titles are re-ripped individually.
        Files are recognised by ``title_owns_output`` (suggested name or ``_tNN``).
        """
        for mkv in glob_media(output_dir, "*.mkv"):
            if not title_owns_output(title, mkv.name):
                continue
            try:
                if mkv.stat().st_size > 0:
                    return True
            except OSError:
                # File vanished or is unreadable between glob and stat (e.g.
                # MakeMKV still finalizing). Treat as "not yet complete" and
                # keep scanning the remaining matches.
                continue
        return False

    @staticmethod
    def _find_title_file(title: DiscTitle, staging: Path | None) -> Path | None:
        """Locate a title's ripped .mkv: its recorded output, else a staging glob."""
        if title.output_filename:
            p = Path(title.output_filename)
            if p.exists():
                return p
        if staging:
            return find_title_output(staging, title)
        return None

    async def reconcile_stuck_titles(self, job_id: int) -> None:
        """Resolve selected titles orphaned in PENDING/RIPPING after a rip finishes.

        A title whose staging file exists is routed into the normal completion path
        (TV → matching; movie → MATCHED); one with no file is
        marked FAILED. Guarantees no selected title is stranded in RIPPING once the
        MakeMKV subprocess has exited (the orphaned-last-title bug). Recovers work
        rather than discarding it.

        Identity gate (walk-away Phase B): with an unanswered identity prompt,
        recovered titles park in QUEUED with no dispatch — same gate as
        ``_on_title_ripped`` — so an orphaned title can't slip into matching
        (or MATCHED, for non-TV) without a confirmed identity.
        """
        recovered: list[tuple[int, Path]] = []
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                return
            result = await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id))
            stuck = [
                t
                for t in result.scalars().all()
                if t.is_selected and t.state in (TitleState.PENDING, TitleState.RIPPING)
            ]
            if not stuck:
                return

            staging = Path(job.staging_path) if job.staging_path else None
            is_tv = job.content_type == ContentType.TV
            identity_pending = self._identity_pending(job)

            for title in stuck:
                file_path = self._find_title_file(title, staging)
                if file_path is None:
                    title.state = TitleState.FAILED
                    if not title.match_details:
                        title.match_details = json.dumps(
                            {"reason": "Ripping ended with no output file"}
                        )
                    session.add(title)
                    logger.warning(
                        f"Job {sanitize_log_value(job_id)}: title "
                        f"{sanitize_log_value(title.title_index)} stuck with no file → FAILED"
                    )
                    await ws_manager.broadcast_title_update(
                        job_id,
                        title.id,
                        TitleState.FAILED.value,
                        error="Ripping ended with no output file",
                    )
                    continue

                title.output_filename = str(file_path)
                # Enqueued for matching → QUEUED (the post-semaphore flip to MATCHING
                # happens in match_single_file once a slot is acquired). Movies skip
                # matching entirely → MATCHED — unless the identity prompt is
                # pending, in which case every type parks in QUEUED.
                title.state = (
                    TitleState.QUEUED if (is_tv or identity_pending) else TitleState.MATCHED
                )
                session.add(title)
                logger.info(
                    f"Job {sanitize_log_value(job_id)}: recovered orphaned title "
                    f"{sanitize_log_value(title.title_index)} "
                    f"({sanitize_log_value(file_path.name)}) → {title.state.value}"
                )
                await ws_manager.broadcast_title_update(
                    job_id,
                    title.id,
                    title.state.value,
                    output_filename=str(file_path),
                )
                if is_tv and not identity_pending:
                    recovered.append((title.id, file_path))
            await session.commit()

        # Queue matching for recovered TV titles (same dispatch as
        # _on_title_ripped), each outside the session above so match tasks own
        # their own sessions.
        for title_id, file_path in recovered:
            await self._dispatch_title_match(job_id, title_id, file_path)

    async def reconcile_and_advance(
        self,
        job_id: int,
        *,
        reason: str = "forced",
        failure_message: str | None = None,
        user_initiated: bool = False,
    ) -> bool:
        """Force a stuck job to its next resting state (watchdog + manual advance).

        Cancels any in-flight rip, resolves every still-active title (PENDING/RIPPING/
        MATCHING) — to REVIEW if its ripped file exists (so the user can assign it),
        else FAILED — then runs the normal completion check, which organizes whatever
        matched and lands the job in COMPLETED or REVIEW_NEEDED. Returns True if the
        job was non-terminal and processed.

        QUEUED is deliberately NOT in the active set below: a queued track is draining
        the global match semaphore, not stuck, so the watchdog must never force it to
        review (a genuinely hung *active* match is caught by the per-track timeout).
        ``user_initiated`` (the Force button) adds one exception: a QUEUED title
        with no match task behind it (``MatchingCoordinator.has_live_match``) is
        orphaned, not draining, and nothing else will ever move it (#776). Titles
        parked QUEUED behind an unanswered identity prompt have no task by design
        and are still left for the answer to release.

        ``reason`` tags the affected titles' ``match_details`` (audit trail).
        ``failure_message`` is the *user-facing* wording for the job as a whole, used
        only if the completion check below actually lands it in FAILED — it lets the
        watchdog say "Ripping stalled …" instead of the generic fallback (#506).
        """
        # Stop any in-flight rip/processing task so it can't race the reconcile.
        # Record WHY first: cancellation is delivered asynchronously (at the rip
        # coroutine's next await), so its CancelledError handler runs concurrently
        # with the rest of this method and needs to tell an internal force-advance
        # apart from a genuine user cancel. See _run_ripping's handler (#506).
        task = self._active_jobs.pop(job_id, None)
        if task is not None:
            if not task.done():
                self._cancel_reasons[job_id] = failure_message or reason
            task.cancel()
        self._extractor.cancel(job_id)

        # NOTE: QUEUED excluded on purpose — see docstring (queued ≠ stuck).
        active = (TitleState.PENDING, TitleState.RIPPING, TitleState.MATCHING)
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job or job.state in (JobState.COMPLETED, JobState.FAILED):
                return False

            result = await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id))
            staging = Path(job.staging_path) if job.staging_path else None
            reap_orphaned_queued = user_initiated and job.identity_prompt_json is None

            for title in result.scalars().all():
                orphaned = (
                    reap_orphaned_queued
                    and title.state == TitleState.QUEUED
                    and not self._matching.has_live_match(title.id)
                    and title.id not in self._splitting
                )
                if not title.is_selected or (title.state not in active and not orphaned):
                    continue
                file_path = self._find_title_file(title, staging)
                if file_path is not None:
                    title.output_filename = str(file_path)
                    title.state = TitleState.REVIEW
                    title.match_details = self._forced_review_details(title.match_details, reason)
                    err = None
                else:
                    title.state = TitleState.FAILED
                    err = "Force-advanced with no output file"
                    if not title.match_details:
                        title.match_details = json.dumps({"reason": err})
                session.add(title)
                logger.info(
                    f"Job {sanitize_log_value(job_id)}: force-advance ({reason}) — title "
                    f"{sanitize_log_value(title.title_index)} → {title.state.value}"
                )
                await ws_manager.broadcast_title_update(
                    job_id,
                    title.id,
                    title.state.value,
                    error=err,
                    output_filename=title.output_filename,
                )
            await session.commit()

            await self._finalization.check_job_completion(session, job_id)

            # If that landed the job in FAILED, make the recorded reason reflect
            # what actually happened (a stall / force-advance) rather than the
            # generic fallback. Never overwrites a specific message.
            if failure_message:
                await self._stamp_generic_failure_reason(session, job_id, failure_message)
        return True

    async def _stamp_generic_failure_reason(self, session, job_id: int, message: str) -> None:
        """Replace a *generic* FAILED reason with a more specific one.

        Only rewrites placeholder wording (``_GENERIC_FAILURE_MESSAGES`` or empty),
        so a precise message from elsewhere — e.g. "Finalization failed: …" — is
        left intact.

        The transition that failed the job already broadcast the generic wording,
        so the correction is re-broadcast here too. Without that, a dashboard open
        at the moment of the stall keeps showing the misleading message until the
        page is reloaded — the very thing this reason exists to fix.
        """
        session.expire_all()
        job = await session.get(DiscJob, job_id)
        if not job or job.state != JobState.FAILED:
            return
        if job.error_message and job.error_message not in _GENERIC_FAILURE_MESSAGES:
            return
        job.error_message = message
        session.add(job)
        await session.commit()
        logger.info(
            f"Job {sanitize_log_value(job_id)}: failure reason set to {sanitize_log_value(message)}"
        )
        # Non-fatal: the DB is already committed, so a broadcast failure must not
        # undo the correction (mirrors the state machine's own broadcast guard).
        try:
            await ws_manager.broadcast_job_update(job_id, JobState.FAILED.value, error=message)
        except Exception:
            logger.warning(
                f"Job {sanitize_log_value(job_id)}: failed to broadcast corrected reason",
                exc_info=True,
            )

    async def skip_title(
        self, job_id: int, title_id: int, *, target: TitleState = TitleState.REVIEW
    ) -> bool:
        """Skip one stuck title: mark it REVIEW (default) or FAILED, then re-check completion.

        Only acts on titles still in an active state (PENDING/RIPPING/MATCHING). Lets the
        user unblock a single track without forcing the whole job forward.
        """
        async with async_session() as session:
            title = await session.get(DiscTitle, title_id)
            if not title or title.job_id != job_id:
                return False
            if title.state not in (
                TitleState.PENDING,
                TitleState.RIPPING,
                TitleState.QUEUED,
                TitleState.MATCHING,
            ):
                return False

            title.state = target
            err = "Skipped by user" if target == TitleState.FAILED else None
            if target == TitleState.FAILED and not title.match_details:
                title.match_details = json.dumps({"reason": "Skipped by user"})
            elif target == TitleState.REVIEW:
                title.match_details = self._forced_review_details(
                    title.match_details, "Skipped by user"
                )
            session.add(title)
            await session.commit()
            logger.info(
                f"Job {sanitize_log_value(job_id)}: title "
                f"{sanitize_log_value(title.title_index)} skipped → {target.value}"
            )
            await ws_manager.broadcast_title_update(job_id, title.id, target.value, error=err)

            await self._finalization.check_job_completion(session, job_id)
        return True

    async def skip_rip_title(self, job_id: int, title_id: int) -> bool:
        """Skip a not-yet-ripped title so MakeMKV does not rip it.

        Acts only on PENDING titles (never one actively RIPPING, already
        terminal, or QUEUED — a QUEUED title is already ripped and sitting on
        disk waiting for a matching slot, so "skip the rip" is meaningless
        there). Marks the title SKIPPED + deselected, registers its index in
        the extractor's live skip-set (honored by the per-title rip loop),
        then re-checks job completion. Returns False if the title is not in a
        skippable state.
        """
        async with async_session() as session:
            title = await session.get(DiscTitle, title_id)
            if not title or title.job_id != job_id:
                return False
            # PENDING only. QUEUED means the title is already ripped and sitting
            # on disk waiting for a matching slot (see TitleState) — "skip the
            # rip" is meaningless there and silently discarded good bytes.
            if title.state != TitleState.PENDING:
                return False

            # Compare-and-set: the rip loop may claim this title (PENDING ->
            # RIPPING) between the read above and this write. A plain ORM write
            # would then overwrite RIPPING with SKIPPED while the title rips, or
            # be overwritten by it, so a skip the API acknowledged would be lost.
            claimed = await session.execute(
                update(DiscTitle)
                .where(DiscTitle.id == title_id, DiscTitle.state == TitleState.PENDING)
                .values(
                    state=TitleState.SKIPPED,
                    is_selected=False,
                    match_details=json.dumps({"reason": "Skipped by user", "skipped": True}),
                )
            )
            if claimed.rowcount != 1:
                await session.rollback()
                return False
            await session.commit()
            # expire_on_commit is off: reload so the completion check below sees
            # the skip rather than the identity map's pre-update row.
            await session.refresh(title)
            title_index = title.title_index

            # Live skip for an in-progress per-title rip loop.
            self._extractor.skip_title_index(job_id, title_index)

            logger.info(
                f"Job {sanitize_log_value(job_id)}: title "
                f"{sanitize_log_value(title_index)} skipped by user -> SKIPPED"
            )
            await ws_manager.broadcast_title_update(job_id, title_id, TitleState.SKIPPED.value)
            await self._finalization.check_job_completion(session, job_id)
        return True

    async def unskip_rip_title(self, job_id: int, title_id: int) -> bool:
        """Reverse a skip while the title's file has not been written yet.

        Allowed only while the title is still SKIPPED and no output file exists.
        Restores PENDING + selected and clears the extractor skip-set entry.
        """
        async with async_session() as session:
            title = await session.get(DiscTitle, title_id)
            if not title or title.job_id != job_id:
                return False
            if title.state != TitleState.SKIPPED:
                return False
            if title.output_filename:
                return False

            title.state = TitleState.PENDING
            title.is_selected = True
            title.match_details = None
            session.add(title)
            await session.commit()
            title_index = title.title_index

            self._extractor.unskip_title_index(job_id, title_index)

            logger.info(
                f"Job {sanitize_log_value(job_id)}: title "
                f"{sanitize_log_value(title_index)} un-skipped -> PENDING"
            )
            await ws_manager.broadcast_title_update(job_id, title_id, TitleState.PENDING.value)
        return True

    @staticmethod
    def _forced_review_details(existing: str | None, reason: str) -> str:
        """Tag a title's match_details as force-advanced/skipped to REVIEW.

        The ``forced_review`` flag tells the auto review-escalation to leave this
        title alone — it was deliberately handed to a human, not flagged by the
        matcher for a deeper retry.
        """
        data: dict = {}
        if existing:
            try:
                parsed = json.loads(existing)
                if isinstance(parsed, dict):
                    data = parsed
            except (json.JSONDecodeError, TypeError):
                data = {}
        data["forced_review"] = True
        data.setdefault("reason", reason)
        return json.dumps(data)

    @staticmethod
    def _phase_timeout(config, state: JobState) -> int | None:
        """Per-phase no-activity ceiling (seconds), or None for resting/untimed states."""
        return {
            JobState.IDENTIFYING: config.timeout_identifying_seconds,
            JobState.BACKING_UP: config.timeout_backing_up_seconds,
            JobState.RIPPING: config.timeout_ripping_seconds,
            JobState.MATCHING: config.timeout_matching_seconds,
            JobState.ORGANIZING: config.timeout_organizing_seconds,
        }.get(state)

    def _rip_task_alive(self, job_id: int) -> bool:
        """Whether the job's registered background task is still running.

        ``_active_jobs`` keeps finished tasks around (nothing prunes on
        success), so membership alone doesn't mean "live" — check done().
        """
        task = self._active_jobs.get(job_id)
        return task is not None and not task.done()

    async def _has_pending_match_work(self, job_id: int) -> bool:
        """True if the job still has tracks QUEUED for or actively MATCHING.

        Such a job is draining the global match queue (``max_concurrent_matches``),
        not stuck — the watchdog must not force its waiting tracks to review. A
        genuinely hung *active* match is caught by the per-track timeout in the
        matcher, which frees the slot so the queue keeps draining.
        """
        async with async_session() as session:
            result = await session.execute(
                select(DiscTitle.id)
                .where(
                    DiscTitle.job_id == job_id,
                    DiscTitle.state.in_((TitleState.QUEUED, TitleState.MATCHING)),
                )
                .limit(1)
            )
            return result.first() is not None

    async def _watchdog_check_job(self, job: DiscJob, config, now: float) -> None:
        """Apply the stale-job timeout to one job (extracted from the loop for testing)."""
        timeout = self._phase_timeout(config, job.state)
        if not timeout or timeout <= 0:
            return
        # Queue-aware: a MATCHING job that still has tracks QUEUED or actively
        # MATCHING is healthy — it's draining the global match queue at
        # max_concurrent_matches, not stuck. Refresh its clock and leave its
        # waiting tracks alone (the original import-storm bug force-advanced them
        # all to REVIEW here). A genuinely hung *active* match is recovered by the
        # per-track timeout in the matcher, which frees the slot to drain the queue.
        #
        # Walk-away B5: the same applies to a RIPPING job whose rip task is gone
        # (e.g. a stale-rip reconcile cancelled it) once its identity question is
        # answered — a mid-rip answer dispatches matching with NO state change, so
        # the drain runs while the job is still RIPPING; re-firing reconcile would
        # dump those in-flight matches to review. Both extra conditions matter:
        # a LIVE rip task keeps the fs-monitor heartbeat as the sole authority (a
        # stalled rip must still trip the timeout even if matches progress), and
        # an UNANSWERED identity prompt means the QUEUED titles are parked, not
        # progressing — the clock stays stale so reconcile keeps re-firing (the
        # accepted B4 residual) until the user answers.
        queue_draining = job.state == JobState.MATCHING or (
            job.state == JobState.RIPPING
            and not self._rip_task_alive(job.id)
            and not self._identity_pending(job)
        )
        if queue_draining and await self._has_pending_match_work(job.id):
            self._last_activity[job.id] = now
            return
        last = self._last_activity.get(job.id)
        if last is None or self._clock_is_from_another_phase(job.id, job.state):
            # First sighting of the job in this phase. Seed the clock so we time
            # from now, not from an unknown past (avoids an instant false trip).
            # A job can reach a phase without the on_transition reset: re-identify
            # resumes a reviewed disc into RIPPING by writing job.state, and the
            # clock left from IDENTIFYING hours earlier failed the rip at once.
            self._last_activity[job.id] = now
            self._activity_state[job.id] = (job.state, now)
            return
        idle = now - last
        grace = SCAN_STALL_GRACE_SECONDS if job.state == JobState.IDENTIFYING else 0
        if idle >= timeout + grace:
            # A stalled BACKUP degrades to a direct rip rather than failing the
            # job, because that is this feature's governing rule: turning the
            # setting on must never make a disc less likely to finish. It bites
            # hardest here, on the scratched disc the feature exists for.
            # backup_disc deliberately has no per-operation stall watchdog and
            # defers to this one, so without this branch the stall case had no
            # fallback anywhere and reconcile_and_advance would fail the job.
            if job.state == JobState.BACKING_UP:
                logger.warning(
                    f"Watchdog: job {job.id} idle {idle:.0f}s in backing_up "
                    f"(timeout {timeout}s), falling back to a direct rip"
                )
                # Retire the in-flight _run_backup task BEFORE falling back, the
                # same way reconcile_and_advance does. Killing only the
                # subprocess is not enough: backup_disc would see the cancel
                # flag, return a failed BackupResult, and that task would run
                # its OWN _fall_back_to_direct_rip. Two independent fallbacks
                # for one job, and since _enter_ripping has no idempotency guard
                # and the state machine allows RIPPING -> RIPPING, the second
                # spawns a second _run_ripping against the same staging dir and
                # title rows. Cancelling first makes the task unwind on
                # CancelledError (a BaseException, so its catch-all does not
                # swallow it) instead of racing us.
                task = self._active_jobs.pop(job.id, None)
                if task is not None and not task.done():
                    task.cancel()
                # Stop the copy before the rip starts, or two makemkvcon
                # processes fight over the drive.
                await asyncio.to_thread(self._extractor.cancel, job.id)
                stall = f"stalled with no progress for {timeout}s"
                await self._fall_back_to_direct_rip(
                    job.id, BACKUP_FAILED, stall, f"the backup {stall}"
                )
                return

            logger.warning(
                f"Watchdog: job {job.id} idle {idle:.0f}s in "
                f"{job.state.value} (timeout {timeout}s) → auto-advancing"
            )
            await self.reconcile_and_advance(
                job.id,
                reason=f"stale timeout in {job.state.value}",
                failure_message=_STALE_PHASE_FAILURE_MESSAGES.get(
                    job.state, "Stalled — no progress after {timeout}s"
                ).format(timeout=timeout),
            )

    async def _watchdog_loop(self) -> None:
        """Periodically auto-advance jobs that have stopped making progress."""
        from app.services.config_service import get_config

        watched = (
            JobState.IDENTIFYING,
            JobState.BACKING_UP,
            JobState.RIPPING,
            JobState.MATCHING,
            JobState.ORGANIZING,
        )
        try:
            while True:
                config = None
                try:
                    config = await get_config()
                except Exception as e:
                    logger.warning(f"Watchdog: could not load config: {e}", exc_info=True)
                poll = (config.watchdog_poll_seconds if config else 60) or 60
                await asyncio.sleep(poll)

                if config is None or not config.watchdog_enabled:
                    continue

                try:
                    async with async_session() as session:
                        result = await session.execute(
                            select(DiscJob).where(DiscJob.state.in_(watched))
                        )
                        jobs = result.scalars().all()

                    now = time.monotonic()
                    for job in jobs:
                        try:
                            await self._watchdog_check_job(job, config, now)
                        except Exception as e:
                            logger.error(
                                f"Watchdog: auto-advance of job {job.id} failed: {e}",
                                exc_info=True,
                            )
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"Watchdog loop iteration failed: {e}", exc_info=True)
        except asyncio.CancelledError:
            logger.info("Watchdog loop cancelled")
            raise

    async def apply_review(
        self,
        job_id: int,
        title_id: int,
        episode_code: str | None = None,
        edition: str | None = None,
        conflict_resolution: str | None = None,
    ) -> None:
        """Apply a user's review decision for a title."""
        # Bind the job into the logging context: this runs straight off an API
        # handler, so without it every line the organize sweep emits (including
        # organizer.py's traceback) is tagged job=- and the diagnostics bundle's
        # "| job=<id> |" grep drops it (#563).
        with job_log_context(job_id):
            # Organization (shutil.move) starts now, so wait for ffmpeg/ffprobe
            # to let go of the file before the rename runs (#642). Bounded:
            # move_media_file retries past a lock that outlives the wait. Kept
            # INSIDE the log context so the "did not stop in time" warning is
            # job-tagged: it is the one line that explains why a later organize
            # hit the retry path at all, so it must survive the bundle's grep.
            await self._prewarmer.cancel_and_wait(job_id)
            await self._finalization.apply_review(
                job_id, title_id, episode_code, edition, conflict_resolution=conflict_resolution
            )
            await self._number_after_review(job_id)

    async def file_movie_as_extras(self, job_id: int) -> int:
        """File a movie job's kept titles under the movie's Extras/ (#813)."""
        with job_log_context(job_id):  # see apply_review (#563)
            await self._prewarmer.cancel_and_wait(job_id)
            return await self._finalization.file_movie_as_extras(job_id)

    async def keep_movie_version(self, job_id: int, title_id: int, edition: str) -> str:
        """File one movie title as another version of the feature (#966)."""
        with job_log_context(job_id):  # see apply_review (#563)
            await self._prewarmer.cancel_and_wait(job_id)
            return await self._finalization.keep_movie_version(job_id, title_id, edition)

    async def set_title_film(self, job_id: int, title_id: int, film: Film | None) -> None:
        """Say which film a ripped movie title is (#1012)."""
        with job_log_context(job_id):
            await self._finalization.set_title_film(job_id, title_id, film)

    async def apply_review_batch(self, job_id: int, decisions: list[dict]) -> None:
        """Apply several review decisions for a job in one atomic pass."""
        with job_log_context(job_id):  # see apply_review (#563)
            # Inside the context for the same reason as apply_review (#642).
            await self._prewarmer.cancel_and_wait(job_id)
            await self._finalization.apply_review_batch(job_id, decisions)
            await self._number_after_review(job_id)

    async def reassign_episode(
        self,
        job_id: int,
        title_id: int,
        episode_code: str,
        edition: str | None = None,
        source: str = "user",
    ) -> None:
        """Manually reassign an episode for a title.

        ``source`` defaults to "user" (manual reassignment). When the user
        accepts an LLM suggestion via the review UI, pass source="ai_llm" so
        downstream consumers can distinguish that path.

        ``episode_code`` may be a single episode ("S01E07"), a combined-track
        range ("S01E01-E03" — one file holding several episodes, as
        segment-format shows put on DVD), or the pseudo-codes "extra"/"skip".
        It is canonicalized here so the DB never holds two spellings of one
        assignment, and rejected up front when it is neither: an unparseable
        code would otherwise sail through review and only fail at organize time,
        after the user thinks the disc is resolved.
        """
        from app.core.episode_codes import canonical_assignment_code

        episode_code = canonical_assignment_code(episode_code)

        async with async_session() as session:
            title = await session.get(DiscTitle, title_id)
            if not title or title.job_id != job_id:
                raise ValueError(f"Title {title_id} not found for job {job_id}")

            title.matched_episode = episode_code
            title.match_confidence = 1.0
            title.match_source = source
            if edition is not None:
                title.edition = edition
            if title.state != TitleState.MATCHED:
                title.state = TitleState.MATCHED
            # A track auto-sorted into Extras that the user reassigns to a real
            # episode must lose the extra flag, or finalize files it back into
            # Extras/ despite the episode code (mirrors _apply_decision_fields).
            title.is_extra = episode_code == "extra"
            # Clear stale review-reason flags describing the PRIOR match attempt:
            # a fresh user assignment supersedes them. Leaving error/message would
            # keep the Inspector's "File exists" badge lit on the new episode, and
            # leaving forced_review would wrongly mark this user pick non-rematchable.
            title.match_details = _strip_review_flags(title.match_details)
            session.add(title)
            await session.commit()

            await ws_manager.broadcast_title_update(
                job_id,
                title.id,
                TitleState.MATCHED.value,
                matched_episode=episode_code,
                match_confidence=1.0,
                match_source=source,
            )

        safe_job = sanitize_log_value(job_id)
        safe_title = sanitize_log_value(title_id)
        safe_episode = sanitize_log_value(episode_code)
        safe_source = sanitize_log_value(source)
        logger.info(
            f"Job {safe_job}: title {safe_title} reassigned to {safe_episode} (source={safe_source})"
        )

    async def amend_title_assignment(self, job_id: int, title_id: int, target: "NewTarget") -> None:
        """Correct a track on a COMPLETED job in place (reassign / extra / discard).

        Moves the organized library file to its new home, updates the DiscTitle, and
        reconciles the fingerprint network (retract old, re-contribute new). The job
        stays COMPLETED — we never re-enter the state machine.

        ``target`` is a contribution_correction.NewTarget.
        """
        from app.core.episode_codes import extras_season, parse_episode_code
        from app.core.organizer import organize_tv_episode, organize_tv_extras
        from app.services.config_service import get_config
        from app.services.contribution_correction import ContributionCorrectionService

        cfg = await get_config()
        library_tv_path = Path(cfg.library_tv_path) if cfg.library_tv_path else None

        async with async_session() as session:
            title = await session.get(DiscTitle, title_id)
            if not title or title.job_id != job_id:
                raise ValueError(f"Title {title_id} not found for job {job_id}")
            job = await session.get(DiscJob, job_id)
            if not job:
                raise ValueError(f"Job {job_id} not found")
            if not title.organized_to:
                raise ValueError("Title has no organized file to amend")

            current = Path(title.organized_to)
            if not current.exists():
                raise ValueError(f"Organized file is missing: {current}")

            show = job.tmdb_name or job.detected_title or job.volume_label
            tmdb_id = str(job.tmdb_id) if job.tmdb_id else None

            if target.kind == "episode":
                if not target.episode_code:
                    raise ValueError("episode_code required for episode reassignment")
                # Off the event loop: an {episode_title} format makes a (cached) TMDB/TVDB
                # roster request, which would otherwise freeze the server on an outage.
                result = await asyncio.to_thread(
                    organize_tv_episode,
                    current,
                    show,
                    target.episode_code,
                    library_path=library_tv_path,
                    conflict_resolution="ask",
                    year=job.tmdb_year,
                    tmdb_id=tmdb_id,
                    ordering=title.episode_ordering or "aired",
                    episode_group_id=title.episode_group_id,
                    episode_namespace=job.episode_namespace,
                    # A kept variant stays a variant when it moves episode (#966).
                    variant=title.edition,
                )
                if not result.get("success"):
                    raise ValueError(result.get("error") or "Organize failed")
                title.matched_episode = target.episode_code
                title.is_extra = False
                title.organized_to = str(result["final_path"])
            else:  # extra or discard — both land in Extras
                codes = [title.matched_episode]
                if not parse_episode_code(title.matched_episode):
                    rows = await session.execute(
                        select(DiscTitle.matched_episode).where(DiscTitle.job_id == job_id)
                    )
                    codes = rows.scalars().all()
                result = organize_tv_extras(
                    current,
                    show,
                    extras_season(job.detected_season, codes),
                    library_path=library_tv_path,
                    disc_number=job.disc_number or 1,
                    title_index=title.title_index,
                    year=job.tmdb_year,
                    tmdb_id=tmdb_id,
                    extra_name=extra_name_for(job, title),
                )
                if not result.get("success"):
                    raise ValueError(result.get("error") or "Organize failed")
                title.matched_episode = None
                title.is_extra = True
                title.organized_to = str(result["final_path"])

            title.match_source = "user"
            title.match_confidence = 1.0
            title.match_details = _strip_review_flags(title.match_details)
            title.organized_from = current.name

            await ContributionCorrectionService().correct_title_contribution(
                session,
                title,
                target,
                job=job,
                enable_contributions=cfg.enable_fingerprint_contributions,
                pseudonym=cfg.contribution_pseudonym,
            )

            session.add(title)
            await session.commit()

            await ws_manager.broadcast_title_update(
                job_id,
                title.id,
                title.state.value,
                matched_episode=title.matched_episode,
                match_confidence=1.0,
                match_source="user",
            )
            await ws_manager.broadcast_job_update(job_id, job.state.value)

        logger.info(
            f"Job {sanitize_log_value(job_id)}: amended title "
            f"{sanitize_log_value(title_id)} -> {sanitize_log_value(target.kind)}"
        )

    def forget_episode_runtimes(self, job_id: int) -> None:
        """Drop a job's cached episode runtimes (after an episode-namespace switch)."""
        self._matching.forget_episode_runtimes(job_id)

    async def rerun_matching(
        self, job_id: int, source_preference: str | None = None, *, keep_parts: bool = False
    ) -> None:
        """Re-run episode matching for all titles in a job (see ``_rerun_matching``)."""
        await self._reset_rematch_state(job_id)
        # If a previous subtitle download failed (e.g. unresolvable label that
        # has since been corrected via re-identification), give the user a
        # recovery path: retry subtitles when they hit "Re-match all".
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            needs_subtitle_retry = (
                job is not None
                and job.content_type == ContentType.TV
                and job.subtitle_status == "failed"
                and job.detected_title
            )
            # Known season: restart that season's download. No season ("match
            # across all seasons", #370): there is no single season to restart,
            # so cancel and let the identification coordinator's prefetch fall
            # back to every season, as the re-identify paths do (#873).
            seasonless_retry_job = (
                job if needs_subtitle_retry and job.detected_season is None else None
            )
            retry_args = (
                (job_id, job.detected_title, job.detected_season)
                if needs_subtitle_retry and job.detected_season is not None
                else None
            )

            # Leave REVIEW_NEEDED for MATCHING so the dashboard's live (WebSocket)
            # view follows the re-matching that now runs in the background. Without
            # this the static review page stays mounted showing only cleared matches.
            if job is not None and job.state == JobState.REVIEW_NEEDED:
                job.state = JobState.MATCHING
                job.conflict_status = None  # drop any stale escalation note
                job.updated_at = datetime.now(UTC)
                await session.commit()
                await ws_manager.broadcast_job_update(
                    job_id,
                    JobState.MATCHING.value,
                    content_type=job.content_type.value,
                    detected_title=job.detected_title,
                    detected_season=job.detected_season,
                    conflict_status="",  # "" overwrites the merged-in stale value
                )

        if retry_args is not None:
            await self._matching.restart_subtitle_download(*retry_args)
        elif seasonless_retry_job is not None:
            # Awaited BEFORE _rerun_matching: the prefetch installs the new
            # subtitle-ready event that matching waits on. Dispatching first
            # would match against the old, already-set event and the missing
            # references.
            await self._matching.cancel_subtitle_download(job_id)
            await self._identification._start_tv_subtitle_prefetch(seasonless_retry_job)

        await self._rerun_matching(job_id, source_preference, keep_parts=keep_parts)

    async def _reset_rematch_state(self, job_id: int) -> None:
        """Start escalation over and clear its persisted note before a full re-match."""
        self._finalization.reset_conflict_passes(job_id)
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if job is None or job.conflict_status is None:
                return
            job.conflict_status = None
            job.updated_at = datetime.now(UTC)
            await session.commit()
            await ws_manager.broadcast_job_update(job_id, job.state.value, conflict_status="")

    async def rematch_single_title(
        self,
        job_id: int,
        title_id: int,
        source_preference: str | None = None,
        deep: bool = False,
    ) -> None:
        """Re-match a single title. Delegates to matching coordinator.

        ``deep`` re-runs the engram matcher at strict scan density + vote gate
        (the same params as conflict escalation), giving a low-confidence title a
        real chance to resolve instead of re-failing at the original depth.

        This is the manual, user-initiated entry point (the only caller is the
        ``/rematch`` route), so it runs ``advisory=True``: the result is surfaced
        in review for confirmation and never auto-organized. Pipeline/escalation/
        conflict callers invoke the coordinator method directly (advisory False).
        """
        # A real (user-initiated) match starts now — stop background prewarming.
        # cancel_for_job prevents future chunks; the in-flight thread still
        # finishes its current chunk (~60 s).
        self._prewarmer.cancel_for_job(job_id)
        await self._matching.rematch_single_title(
            job_id,
            title_id,
            source_preference,
            num_points=STRICT_SCAN_POINTS if deep else None,
            min_vote_count=STRICT_MIN_VOTES if deep else None,
            advisory=True,
        )

    async def rematch_conflict(self, job_id: int, episode_code: str) -> dict:
        """Deep re-match every title claiming ``episode_code`` (strict params).

        Returns ``{"dispatched": [...], "skipped": [{"title_id", "reason"}]}``.
        """
        return await self._matching.rematch_conflict(
            job_id,
            episode_code,
            num_points=STRICT_SCAN_POINTS,
            min_vote_count=STRICT_MIN_VOTES,
        )

    async def process_matched_titles(self, job_id: int) -> dict:
        """Process all matched titles for a job."""
        # Route-driven organize sweep: bind the job so its lines land in the
        # diagnostics bundle rather than being tagged job=- (see apply_review, #563).
        with job_log_context(job_id):
            return await self._finalization.process_matched_titles(job_id)

    async def advance_job(self, job_id: int) -> str:
        """Manually advance a job to the next state. Returns new state."""
        state_flow = {
            JobState.IDLE: JobState.IDENTIFYING,
            JobState.IDENTIFYING: JobState.RIPPING,
            JobState.BACKING_UP: JobState.RIPPING,
            JobState.RIPPING: JobState.MATCHING,
            JobState.MATCHING: JobState.ORGANIZING,
            JobState.ORGANIZING: JobState.COMPLETED,
            JobState.REVIEW_NEEDED: JobState.RIPPING,
        }

        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                raise ValueError(f"Job {job_id} not found")

            old_state = job.state
            next_state = state_flow.get(job.state)
            if not next_state:
                raise ValueError(f"Cannot advance from state: {job.state}")

            if old_state == JobState.BACKING_UP and next_state == JobState.RIPPING:
                # Mirror _record_backup_status: mark the synthetic backup
                # complete and point source_spec at it, so a simulated job
                # behaves like the real backup-then-rip handoff.
                job.backup_status = BACKUP_COMPLETED
                if job.backup_path:
                    job.source_spec = f"file:{job.backup_path}"

            job.state = next_state
            job.updated_at = datetime.now(UTC)
            if next_state == JobState.COMPLETED:
                job.progress_percent = 100.0
            if next_state in (JobState.COMPLETED, JobState.FAILED):
                # lightweight sim-only path skips the state machine; uphold its
                # terminal prompt-clear invariant by hand
                job.identity_prompt_json = None
            await session.commit()

            await ws_manager.broadcast_job_update(job_id, next_state.value)
            return next_state.value

    async def advance_job_via_state_machine(self, job_id: int) -> str:
        """Advance a job one step through the state machine, firing all registered callbacks.

        Unlike advance_job(), this goes through state_machine.transition() so terminal
        callbacks (e.g. Discord notifications, contribution enqueue) fire on COMPLETED/FAILED.
        """
        state_flow = {
            JobState.IDLE: JobState.IDENTIFYING,
            JobState.IDENTIFYING: JobState.RIPPING,
            JobState.BACKING_UP: JobState.RIPPING,
            JobState.RIPPING: JobState.MATCHING,
            JobState.MATCHING: JobState.ORGANIZING,
            JobState.ORGANIZING: JobState.COMPLETED,
            JobState.REVIEW_NEEDED: JobState.RIPPING,
        }

        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                raise ValueError(f"Job {job_id} not found")

            old_state = job.state
            next_state = state_flow.get(job.state)
            if not next_state:
                raise ValueError(f"Cannot advance from state: {job.state}")

            if old_state == JobState.BACKING_UP and next_state == JobState.RIPPING:
                job.backup_status = BACKUP_COMPLETED
                if job.backup_path:
                    job.source_spec = f"file:{job.backup_path}"

            ok = await state_machine.transition(job, next_state, session)
            if not ok:
                raise ValueError(f"State machine rejected: {job.state} -> {next_state}")

        return next_state.value

    async def fail_job_via_state_machine(self, job_id: int, reason: str) -> None:
        """Transition a job to FAILED through the state machine, firing all registered callbacks."""
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                raise ValueError(f"Job {job_id} not found")
            if job.state in (JobState.COMPLETED, JobState.FAILED):
                raise ValueError("Job already in terminal state")
            await state_machine.transition_to_failed(job, session, error_message=reason)

    # --- Simulation (delegated) ---

    async def simulate_disc_insert(self, params: dict) -> int:
        """Simulate a disc insertion for testing purposes."""
        return await self._simulation.simulate_disc_insert(params)

    async def simulate_disc_insert_realistic(self, params: dict) -> int:
        """Simulate disc insertion using real MKV files from staging."""
        return await self._simulation.simulate_disc_insert_realistic(params)

    # --- Ripping ---

    async def _transition_title_out_of_ripping(
        self,
        job_id: int,
        title_id: int,
        content_type: ContentType,
        expected_size: int,
        actual_size: int,
        *,
        on_error_level: int = logging.WARNING,
    ) -> None:
        """Transition a no-longer-active title out of RIPPING.

        TV titles move to QUEUED (enqueued for matching; the QUEUED→MATCHING flip
        happens once a match slot is acquired), movie titles to MATCHED. Only acts
        on titles currently in RIPPING. Failures are logged at ``on_error_level``
        and swallowed so progress tracking is never interrupted.

        Identity gate (walk-away Phase B): mirrors ``_on_title_ripped`` — when
        the job carries an unanswered identity prompt, every content type parks
        in QUEUED regardless of ``content_type``, so a pending-prompt + fs-monitor
        poll-timing race cannot leak a title to MATCHED and make it invisible to
        ``dispatch_pending_matches`` (which only releases QUEUED titles).
        """
        is_tv = content_type == ContentType.TV
        try:
            async with async_session() as sess:
                title_db = await sess.get(DiscTitle, title_id)
                if title_db and title_db.state == TitleState.RIPPING:
                    job = await sess.get(DiscJob, job_id)
                    identity_pending = self._identity_pending(job)
                    new_state = (
                        TitleState.QUEUED if (is_tv or identity_pending) else TitleState.MATCHED
                    )
                    title_db.state = new_state
                    sess.add(title_db)
                    await sess.commit()
                    await ws_manager.broadcast_title_update(
                        job_id,
                        title_db.id,
                        new_state.value,
                        expected_size_bytes=expected_size,
                        actual_size_bytes=actual_size,
                    )
        except Exception:
            logger.log(
                on_error_level,
                f"Failed to transition title {title_id} out of RIPPING (Job {job_id})",
                exc_info=True,
            )

    async def rerip_titles(self, job_id: int, title_ids: list[int]) -> None:
        """Re-rip specific rip-failed titles using the disc currently in the drive.

        Reuses the normal rip→match→complete machinery for a focused subset:
        transitions the job back to RIPPING (also blocking spurious reinserts),
        deletes each title's stale staging file so MakeMKV overwrites cleanly,
        re-rips only ``title_ids``, and lets the existing title-complete/-error
        callbacks drive re-matching and completion (Feature C).
        """
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                return
            titles = []
            for tid in title_ids:
                t = await session.get(DiscTitle, tid)
                if t and t.job_id == job_id and t.state == TitleState.REVIEW:
                    titles.append(t)
            if not titles:
                logger.info(
                    f"Job {sanitize_log_value(job_id)}: no eligible titles to re-rip "
                    f"({sanitize_log_value(title_ids)})"
                )
                return

            # A re-rip writes its output into the job's staging dir; without one
            # there is nowhere to put it (e.g. a seed/debug job leaves
            # staging_path unset). Bail BEFORE the state transition so the job is
            # never stranded in RIPPING.
            if not job.staging_path:
                logger.error(
                    f"Job {sanitize_log_value(job_id)}: cannot re-rip — staging_path is not set"
                )
                return

            # Re-rip reads whatever the job reads, not always the drive: after a
            # backup the disc has already been ejected and source_spec points at
            # the copy, so targeting drive_id would find an empty drive.
            # Resolved BEFORE the state transition so a job with no MakeMKV
            # source at all is never stranded in RIPPING.
            try:
                source = DiscSource.from_job(job)
            except ValueError as e:
                logger.error(f"Job {sanitize_log_value(job_id)}: cannot re-rip: {e}")
                return

            # Un-hide a cleared job that is being actively re-processed.
            if job.cleared_at is not None:
                job.cleared_at = None
                session.add(job)

            # REVIEW_NEEDED -> RIPPING (valid; also makes a spurious reinsert an
            # unconditional drive-busy block during the re-rip). Bail if the job
            # can't transition (e.g. a double sentinel fire while already RIPPING):
            # transition() returns False and makes no state change.
            if not await state_machine.transition(job, JobState.RIPPING, session):
                logger.warning(
                    f"Job {sanitize_log_value(job_id)}: cannot re-rip — invalid transition "
                    f"from {sanitize_log_value(job.state.value)} to RIPPING; skipping."
                )
                return

            staging_dir = Path(job.staging_path)
            staging_dir.mkdir(parents=True, exist_ok=True)
            drive_id = job.drive_id

            for t in titles:
                t.rerip_attempts = (t.rerip_attempts or 0) + 1
                t.state = TitleState.RIPPING
                if t.output_filename:
                    old = Path(t.output_filename)
                    try:
                        if old.exists():
                            old.unlink()
                    except OSError as e:
                        logger.warning(
                            f"Job {sanitize_log_value(job_id)}: could not remove stale file "
                            f"{sanitize_log_value(old)}: {e}"
                        )
                t.output_filename = None
                session.add(t)
                await ws_manager.broadcast_title_update(job_id, t.id, TitleState.RIPPING.value)
            await session.commit()

            subset_sorted = sorted(titles, key=lambda x: x.title_index)
            rip_indices = [t.title_index for t in subset_sorted]
            for t in subset_sorted:
                session.expunge(t)

        self._note_activity(job_id)

        def on_title_complete(idx: int, path: Path):
            future = asyncio.run_coroutine_threadsafe(
                self._on_title_ripped(job_id, idx, path, subset_sorted), self._loop
            )

            def _check(fut):
                try:
                    fut.result(timeout=30)
                except Exception as e:  # noqa: BLE001 — surface, never swallow
                    logger.exception(f"[RERIP] _on_title_ripped failed (Job {job_id}): {e}")

            future.add_done_callback(_check)

        def on_title_error(cmd_idx: int, reason: str):
            list_idx = cmd_idx - 1
            if not (0 <= list_idx < len(subset_sorted)):
                logger.error(
                    f"Job {sanitize_log_value(job_id)}: re-rip title error "
                    f"cmd_idx={sanitize_log_value(cmd_idx)} out of range"
                )
                return
            title_id_err = subset_sorted[list_idx].id
            future = asyncio.run_coroutine_threadsafe(
                self._matching.route_rip_failure_to_review(
                    job_id, title_id_err, "rip_stalled", reason
                ),
                self._loop,
            )

            def _check_err(fut):
                # Mirror on_title_complete: a failure inside the threadsafe
                # coroutine would otherwise be swallowed, leaving the title in
                # RIPPING with no recovery path and nothing in the logs.
                try:
                    fut.result(timeout=30)
                except Exception as e:  # noqa: BLE001 — surface, never swallow
                    logger.exception(
                        f"[RERIP] route_rip_failure_to_review failed (Job {job_id}): {e}"
                    )

            future.add_done_callback(_check_err)

        from app.core.discdb_exporter import get_makemkv_log_dir
        from app.services.config_service import get_config

        cfg = await get_config()
        stall_timeout = cfg.ripping_stall_timeout if cfg else 120.0

        result = await self._extractor.rip_titles(
            source,
            staging_dir,
            title_indices=rip_indices,
            title_complete_callback=on_title_complete,
            stall_timeout=stall_timeout,
            title_error_callback=on_title_error,
            log_dir=get_makemkv_log_dir(job_id),
            job_id=job_id,
            # Keep the original rip's output: it is usually what explains why
            # this title needed a re-rip.
            log_append=True,
            own_names={t.suggested_filename for t in subset_sorted if t.suggested_filename},
        )
        if result.profile_note:
            await self._record_profile_note(job_id, result.profile_note)

        # A clean MakeMKV failure (disc unreadable) returns success=False without
        # a per-title stall callback — route any still-RIPPING title back to review.
        if not result.success:
            async with async_session() as session:
                for t in subset_sorted:
                    db_t = await session.get(DiscTitle, t.id)
                    if db_t and db_t.state == TitleState.RIPPING:
                        await self._matching.route_rip_failure_to_review(
                            job_id, t.id, "incomplete_rip", INCOMPLETE_RIP_MESSAGE
                        )

        # Free the drive for the next disc. The aborted_for_eject guard is the
        # same rule as the `ejected_mid_rip` check at the end of _run_ripping,
        # applied twice: eject_disc_for_job has already opened the tray and
        # already sent its own "Stopped early" ping, so releasing again here
        # would re-eject and contradict it with a "Re-rip" for a rip that was
        # aborted. Note an eject returns success=True, so the failure branch
        # above does not cover this.
        #
        # Gated on the source being physical for the same reason as the end of
        # _run_ripping: a re-rip that read a backup folder or an ISO never held
        # the drive, so there is nothing to eject and nothing to notify about.
        if not result.aborted_for_eject and source.is_physical:
            from app.core.discord_notifier import RIP_OUTCOME_RERIP

            await self._release_drive(job_id, drive_id, RIP_OUTCOME_RERIP)

    async def rerip_title_manual(self, job_id: int, title_id: int) -> None:
        """Manually re-rip one title using the disc currently in the drive.

        Verifies the inserted disc matches the job by ContentHash and bypasses
        the automatic retry cap (the user explicitly asked). Spawns the re-rip in
        the background so the request returns promptly (Feature C).
        """
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            title = await session.get(DiscTitle, title_id)
            if not job or not title or title.job_id != job_id:
                raise ValueError("Job or title not found")
            if title.state != TitleState.REVIEW:
                raise ValueError("Title is not awaiting re-rip")
            if job.state != JobState.REVIEW_NEEDED:
                # rerip_titles can only transition REVIEW_NEEDED -> RIPPING; a
                # busy job (RIPPING/MATCHING/ORGANIZING) would silently no-op.
                raise ValueError("Job is not awaiting re-rip review")
            drive_id = job.drive_id
            job_hash = job.content_hash

        current_hash = await self._compute_disc_hash(drive_id)
        if not current_hash:
            raise ValueError("No readable disc in the drive — insert the matching disc first")
        if job_hash:
            if current_hash != job_hash:
                raise ValueError("A different disc is in the drive — insert the original disc")
        else:
            # Pre-#369 jobs (and seed/debug jobs) may have no stored ContentHash;
            # we can't verify disc identity. Allow the user-initiated re-rip but
            # log the bypass so it's visible rather than silent.
            logger.warning(
                f"Job {sanitize_log_value(job_id)}: content_hash not set — skipping "
                f"disc-identity check for manual re-rip"
            )

        task = asyncio.create_task(
            with_job_log_context(job_id, self.rerip_titles(job_id, [title_id]))
        )
        task.add_done_callback(lambda t, jid=job_id: self._on_task_done(t, jid))
        self._active_jobs[job_id] = task

    # --- Backup phase (backup_before_rip) ---------------------------------

    async def _run_backup(self, job_id: int) -> None:
        """Copy the whole disc to the backup shelf, then rip from the copy.

        Every backup problem degrades to a direct rip from the drive, which is
        exactly what the job would have done with the setting off: turning
        backups on must never make a disc less likely to finish. The single
        exception is a backup that SUCCEEDED but whose re-scan cannot be
        reconciled against the disc scan. That parks for review instead of
        falling back, because the drive has already been released by then and
        the disc may be out of it.

        Self-tags its log context (see apply_review, #563) so the phase's lines
        carry ``job=<id>`` however the coroutine was reached, not only when a
        spawner wrapped it in ``with_job_log_context``.
        """
        with job_log_context(job_id):
            await self._number_later_discs(job_id)
            try:
                outcome = await self._copy_disc_to_backup(job_id)
            except Exception as e:
                # Catch-all on purpose: an unforeseen failure in the backup
                # phase must still leave the job rippable, never dead.
                # CancelledError is a BaseException, so a user cancel or a
                # shutdown still propagates.
                logger.exception(
                    f"Job {sanitize_log_value(job_id)}: backup phase failed unexpectedly"
                )
                await self._fall_back_to_direct_rip(
                    job_id, BACKUP_FAILED, str(e), f"the backup failed unexpectedly: {e}"
                )
                return
            finally:
                self._backup_claims.pop(job_id, None)

            if outcome is None:
                # Already fell back to a direct rip (or the job row is gone).
                return

            from app.core.discord_notifier import RIP_OUTCOME_BACKED_UP

            drive_id, dest = outcome
            # The tail gets its OWN guard, and it degrades to review rather than
            # to a direct rip. By here the copy has succeeded, so source_spec
            # already points at it: a "direct rip" would read the copy with
            # unreconciled title indices, which is precisely the silent
            # mis-file reconciliation exists to prevent. Without this guard an
            # exception below (a DB error in the reconcile commit, say) killed
            # the task outright, leaving the job parked in BACKING_UP with no
            # owner until the watchdog fell it back into exactly that rip.
            try:
                # _release_drive is the documented single chokepoint for "Engram
                # is done with this disc", and a completed backup satisfies it
                # literally: the disc is copied, so it can leave the drive. It
                # runs BEFORE reconciling so even an unreconcilable backup frees
                # it.
                await self._release_drive(job_id, drive_id, RIP_OUTCOME_BACKED_UP)
                if await self._reconcile_backup_titles(job_id, dest):
                    await self._enter_ripping(job_id)
            except Exception as e:
                logger.exception(
                    f"Job {sanitize_log_value(job_id)}: failed after the copy completed"
                )
                await self._park_backup_for_review(
                    job_id,
                    f"The disc was copied to {dest}, but Engram could not confirm "
                    f"which title is which afterwards ({e}). The backup is safe; "
                    f"re-run matching or re-import it to continue.",
                )

    async def _claim_backup_destination(self, job: DiscJob, dest: Path) -> Path:
        """Reserve ``dest`` for ``job``, or a sibling if another disc has it.

        Without this, a disc sharing another's (wrong) identity adopts that
        disc's finished backup and is ejected without ever being copied.
        """
        async with self._backup_claim_lock:
            choice = dest
            earlier = await self._own_earlier_backups(job, dest)
            for candidate in (*earlier, dest, *alternative_destinations(dest, job)):
                choice = candidate
                if not await self._holds_another_disc(job, candidate):
                    break
            if choice != dest:
                logger.warning(
                    f"Job {sanitize_log_value(job.id)}: discs share the folder name "
                    f"{sanitize_log_value(dest)}; this one uses {sanitize_log_value(choice)}"
                )
            self._backup_claims[job.id] = _BackupClaim(choice, job.content_hash, job.volume_label)
            return choice

    async def _holds_another_disc(self, job: DiscJob, dest: Path) -> bool:
        """Whether ``dest`` is being written from, or already holds, another disc.

        A folder no job recorded counts as this disc's, as it always has.
        """
        for job_id, claim in self._backup_claims.items():
            if job_id != job.id and claim.dest == dest:
                return not _is_same_disc(job, claim)
        if not await asyncio.to_thread(_has_existing_backup, dest):
            return False
        async with async_session() as session:
            owners = (
                (
                    await session.execute(
                        select(DiscJob).where(
                            DiscJob.backup_path == str(dest),
                            DiscJob.backup_status == BACKUP_COMPLETED,
                            DiscJob.id != job.id,
                        )
                    )
                )
                .scalars()
                .all()
            )
        # Any, not the latest: before folders were kept apart, a job could record
        # another disc's backup as its own. Copying again is the safe answer.
        return any(not _is_same_disc(job, owner) for owner in owners)

    async def _own_earlier_backups(self, job: DiscJob, dest: Path) -> list[Path]:
        """Folders beside ``dest`` this disc was backed up to before, latest first."""
        if not job.content_hash:
            return []
        async with async_session() as session:
            paths = (
                (
                    await session.execute(
                        select(DiscJob.backup_path)
                        .where(
                            DiscJob.content_hash == job.content_hash,
                            DiscJob.backup_status == BACKUP_COMPLETED,
                            DiscJob.backup_path.is_not(None),
                            DiscJob.id != job.id,
                        )
                        .order_by(DiscJob.id.desc())
                    )
                )
                .scalars()
                .all()
            )
        beside = [
            path
            for path in map(Path, dict.fromkeys(paths))
            if path.parent == dest.parent and path.name.startswith(f"{dest.name} - ")
        ]
        return [p for p in beside if await asyncio.to_thread(_has_existing_backup, p)]

    async def _copy_disc_to_backup(self, job_id: int) -> tuple[str, Path] | None:
        """Run the backup itself, returning ``(drive_id, dest)`` on success.

        Returns None when the job fell back to a direct rip (every failure
        mode does) or when the job row has disappeared. Mirrors _run_ripping's
        session discipline: a short-lived setup session, released before the
        potentially multi-hour copy is awaited, so no aiosqlite connection is
        held across it.
        """
        safe_job = sanitize_log_value(job_id)
        loop = asyncio.get_running_loop()

        from app.core.discdb_exporter import get_makemkv_log_dir
        from app.services.config_service import get_config

        config = await get_config()

        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                return None
            drive_id = job.drive_id
            titles = (
                (await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id)))
                .scalars()
                .all()
            )
            # The disc-size estimate: the scan's per-title sizes are all we know
            # before the copy starts.
            total_bytes = sum(t.file_size_bytes or 0 for t in titles)
            dest = backup_destination(job, config) if config else None
        # Setup session released: nothing is held across the copy.

        if dest is None:
            await self._skip_backup(job_id, "not_configured", "no backup location is configured")
            return None

        dest = await self._claim_backup_destination(job, dest)

        # Both probes below touch the filesystem, and the backup shelf is
        # routinely a network share or a spun-down external disk where a stat or
        # a disk_usage can block for seconds. Off the event loop they go, for the
        # same reason api.routes.import_browse does it.
        if await asyncio.to_thread(_has_existing_backup, dest):
            logger.info(f"Job {safe_job}: reusing the existing backup at {dest}")
            await self._record_backup_status(
                job_id, BACKUP_COMPLETED, dest=dest, use_as_source=True
            )
            return drive_id, dest

        if not await asyncio.to_thread(has_room_for_backup, dest, total_bytes):
            await self._skip_backup(
                job_id, "insufficient_space", f"not enough free space for a backup at {dest}"
            )
            return None

        disc_spec = await resolve_disc_index(drive_id, config.makemkv_path)
        if not disc_spec:
            await self._skip_backup(
                job_id,
                "no_disc_index",
                f"MakeMKV could not address drive {sanitize_log_value(drive_id)} as a disc index",
            )
            return None

        await self._record_backup_status(job_id, BACKUP_PENDING, dest=dest)

        last_percent = -1

        def on_progress(percent: float) -> None:
            """Extractor-thread progress callback, throttled to whole percent.

            A 40 GB copy emits progress constantly and every message fans out
            to every connected client, so anything finer than one message per
            percent is pure noise on the wire.
            """
            nonlocal last_percent
            whole = int(percent)
            if whole <= last_percent:
                return
            last_percent = whole
            current = int(total_bytes * percent / 100) if total_bytes > 0 else 0
            self._note_activity(job_id)
            asyncio.run_coroutine_threadsafe(
                event_broadcaster.broadcast_backup_progress(job_id, current, total_bytes),
                loop,
            )

        result = await self._extractor.backup_disc(
            DiscSource.for_drive_index(drive_id, disc_spec),
            dest,
            progress_callback=on_progress,
            log_dir=get_makemkv_log_dir(job_id),
            job_id=job_id,
        )

        if not result.success:
            reason = result.error_message or "the backup did not complete"
            await self._fall_back_to_direct_rip(
                job_id, BACKUP_FAILED, reason, f"the backup failed: {reason}"
            )
            return None

        if result.already_existed:
            # The destination appeared while this copy was running, so what is
            # on disk is not the copy this run just made and verified. Keeping
            # it is right (never clobber a complete backup) but it is worth
            # saying, because the extraction that follows reads it.
            logger.warning(
                f"Job {safe_job}: {dest} already existed when the copy finished; "
                f"extraction will read that, not this run's copy"
            )

        final_dest = result.dest or dest
        await self._record_backup_status(
            job_id, BACKUP_COMPLETED, dest=final_dest, use_as_source=True
        )
        logger.info(f"Job {safe_job}: backed up to {final_dest}; extraction will read from it")
        return drive_id, final_dest

    async def _record_backup_status(
        self,
        job_id: int,
        status: str,
        reason: str | None = None,
        *,
        dest: Path | None = None,
        use_as_source: bool = False,
    ) -> None:
        """Persist the backup's outcome on the job row (own short-lived session).

        ``use_as_source`` is what actually redirects extraction: it points
        ``source_spec`` at ``file:<dest>`` so every later MakeMKV call reads the
        copy instead of the drive. Deliberately separate from writing
        ``backup_path``, which is also written for a *pending* backup so a
        crashed copy can still be found.
        """
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                return
            job.backup_status = status
            job.backup_status_reason = reason
            if dest is not None:
                job.backup_path = str(dest)
                if use_as_source:
                    job.source_spec = f"file:{dest}"
            job.updated_at = datetime.now(UTC)
            await session.commit()

    async def _record_profile_note(self, job_id: int, note: str | None) -> None:
        """Store why this job's rip ignored the custom MakeMKV profile (#993)."""
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if job is None or job.makemkv_profile_note == note:
                return
            job.makemkv_profile_note = note
            await session.commit()

    async def _skip_backup(self, job_id: int, code: str, detail: str) -> None:
        """Record a backup that was never attempted, and rip from the drive.

        ``detail`` (not ``code``) is what gets persisted. The failure path
        already stores prose in ``backup_status_reason``, and the history detail
        panel has no dictionary to expand "not_configured" with, so storing the
        short code here meant a skipped backup could only be explained by
        digging through logs. Nothing machine-reads the codes; they stay in the
        log line for grepping.
        """
        logger.debug(f"Job {sanitize_log_value(job_id)}: backup skipped ({code})")
        await self._fall_back_to_direct_rip(job_id, BACKUP_SKIPPED, detail, detail)

    async def _fall_back_to_direct_rip(
        self, job_id: int, status: str, reason: str, detail: str
    ) -> None:
        """Degrade to today's behaviour: rip straight from the disc.

        The drive is deliberately NOT released here: extraction still needs the
        disc in it. ``source_spec`` is left alone for the same reason.
        """
        logger.warning(f"Job {sanitize_log_value(job_id)}: {detail}; ripping from the disc instead")
        await self._record_backup_status(job_id, status, reason)
        await self._enter_ripping(job_id)

    async def _enter_ripping(self, job_id: int) -> None:
        """Transition to RIPPING and spawn the rip, exactly as start_ripping does."""
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                return
            if not await state_machine.transition(job, JobState.RIPPING, session):
                logger.error(
                    f"Job {sanitize_log_value(job_id)}: cannot enter RIPPING from "
                    f"{job.state.value}; not starting the rip"
                )
                return

        task = asyncio.create_task(with_job_log_context(job_id, self._run_ripping(job_id)))
        task.add_done_callback(lambda t, jid=job_id: self._on_task_done(t, jid))
        self._active_jobs[job_id] = task

    async def _park_backup_for_review(self, job_id: int, reason: str) -> None:
        """Park a job whose copy succeeded but whose follow-up did not.

        Best-effort and never raises: it is the last stop on a path that is
        already handling a failure, so a second failure here must not replace
        one bad outcome with an unhandled exception.
        """
        try:
            async with async_session() as session:
                job = await session.get(DiscJob, job_id)
                if job is None:
                    return
                await state_machine.transition_to_review(job, session, reason=reason)
        except Exception:
            logger.exception(f"Job {sanitize_log_value(job_id)}: could not park the job for review")

    async def _reconcile_backup_titles(self, job_id: int, dest: Path) -> bool:
        """Re-scan the backup and line its titles up with the stored ones.

        Returns True when the job may proceed to ripping (the enumeration was
        identical, or it was remapped unambiguously and the rows were updated).
        Returns False after parking the job in REVIEW_NEEDED: ripping the wrong
        index files an episode under another episode's name with no error
        anywhere, so a guess is never worth making.
        """
        safe_job = sanitize_log_value(job_id)

        from app.core.discdb_exporter import get_makemkv_log_dir

        try:
            scanned, _ = await self._extractor.scan_disc(
                DiscSource.for_backup(dest), log_dir=get_makemkv_log_dir(job_id), job_id=job_id
            )
        except Exception as e:
            # Any scan failure (timeout, missing binary, unreadable copy) is
            # treated as an empty scan, which reconcile_titles reports as
            # AMBIGUOUS and so parks for review. Crashing here would leave the
            # job stranded mid-phase instead.
            logger.warning(f"Job {safe_job}: could not scan the backup at {dest}: {e}")
            scanned = []

        async with async_session() as session:
            rows = (
                (
                    await session.execute(
                        select(DiscTitle)
                        .where(DiscTitle.job_id == job_id)
                        .order_by(DiscTitle.title_index)
                    )
                )
                .scalars()
                .all()
            )
            result = reconcile_titles(list(rows), list(scanned))

            if result.outcome is ReconcileOutcome.AMBIGUOUS:
                job = await session.get(DiscJob, job_id)
                if not job:
                    return False
                reason = (
                    f"The disc was backed up to {dest}, but its tracks could not be matched "
                    f"to the tracks Engram found on the disc, so it will not guess which "
                    f"track to rip. {result.reason or ''} The backup itself is safe and "
                    f"nothing has been deleted."
                ).strip()
                await state_machine.transition_to_review(job, session, reason=reason)
                logger.warning(
                    f"Job {safe_job}: the backup re-scan is unreconcilable; parked for review"
                )
                return False

            # Both surviving outcomes rewrite the rip targets from the backup's
            # own enumeration.
            #
            # title_index is not the only one that matters:
            # ripping_helpers.expected_native_index PREFERS output_index, and
            # every site that maps a produced "..._tNN.mkv" back onto a row goes
            # through it. A remap that rewrote only title_index therefore left
            # the resolution sites reading a stale disc-scan number: two titles
            # the backup enumerated in the opposite order would resolve onto
            # each other's rows, filing one episode under the other's name with
            # no error anywhere, which is the exact mis-file this reconciliation
            # exists to prevent.
            #
            # Clearing output_index instead was rejected: the fallback is
            # title_index, and MakeMKV's native _tNN is not guaranteed to equal
            # the scan-order index (issue #517). It is re-derived from the
            # backup scan's suggested filename with the same helper
            # identification_coordinator uses, so the two paths cannot drift.
            # None is written when the backup scan supplied no suggested
            # filename: that is the legitimate fall-back-to-title_index case.
            #
            # This runs on the IDENTICAL path too (where the mapping is the
            # identity), because backup_reconcile._is_identical deliberately
            # does not compare disc_title: a backup can enumerate identically
            # and still suggest different _tNN numbers.
            scanned_by_index = {sc.index: sc for sc in scanned}
            changed = 0
            for row in rows:
                new_index = result.remap.get(row.title_index, row.title_index)
                matched = scanned_by_index.get(new_index)
                if matched is None:
                    continue
                suggested = getattr(matched, "disc_title", "") or ""
                native = title_index_from_filename(suggested)
                if (
                    new_index == row.title_index
                    and native == row.output_index
                    and (suggested or None) == row.suggested_filename
                ):
                    continue
                row.title_index = new_index
                row.output_index = native
                # Re-derived with output_index for the same reason: the backup is
                # what MakeMKV now rips from, and it names the files (#958).
                row.suggested_filename = suggested or None
                session.add(row)
                changed += 1

            # TheDiscDB's title mappings are keyed by title_index as well: they
            # were bound to the DISC scan's indices (bind_mappings_to_scan), and
            # matching pairs them with rows by `m.index == title.title_index`,
            # as does the MainMovie pick after ripping. Renumbering the rows
            # without them hands each episode name to whichever title the
            # backup enumerated at that position, at full confidence. On Linux
            # this is the common case, not an edge: MakeMKV lists a backup's
            # playlists in directory order, which on ext4 is hash order, while
            # a disc's UDF filesystem lists them sorted.
            remapped, moved = 0, None
            if result.remap:
                job = await session.get(DiscJob, job_id)
                if job is not None:
                    remapped, moved = self._remap_discdb_mappings(job, result.remap)
                    if remapped:
                        session.add(job)

            if changed or remapped:
                await session.commit()
                # Memory follows only a committed renumbering: were it ahead of
                # the rows, a re-run would pair it with the old indices.
                if remapped:
                    self._matching.set_discdb_mappings(job_id, moved)
                logger.info(
                    f"Job {safe_job}: rewrote {changed} title rows and {remapped} TheDiscDB "
                    f"mappings from the backup scan ({len(result.remap)} index remaps)"
                )

        return True

    def _remap_discdb_mappings(
        self, job: DiscJob, remap: dict[int, int]
    ) -> tuple[int, list | None]:
        """Renumber the job's TheDiscDB mappings with a backup re-scan's remap.

        Rewrites ``discdb_mappings_json``, the source whenever it is set: it is
        committed with the title rows, so it is always numbered as they are,
        where the in-memory mappings are not after a failed commit. The caller
        commits and then sets the returned mappings in memory.

        ``remap`` covers every stored title row. A mapping whose index is not
        among them is dropped: after a renumbering its old index could name a
        different title, and an unmapped title is matched by audio instead,
        which is the safe side. Returns how many mappings changed or went, and
        the renumbered mappings (None when none did).
        """
        from dataclasses import asdict, replace

        from app.core.discdb_classifier import DiscDbTitleMapping

        safe_job = sanitize_log_value(job.id)
        if job.discdb_mappings_json:
            try:
                mappings = [DiscDbTitleMapping(**m) for m in json.loads(job.discdb_mappings_json)]
            except (ValueError, TypeError):
                logger.warning(f"Job {safe_job}: malformed discdb_mappings_json, not remapping")
                return 0, None
        else:
            mappings = list(self._matching.get_discdb_mappings(job.id))
        if not mappings:
            return 0, None

        moved: list[DiscDbTitleMapping] = []
        touched = 0
        for m in mappings:
            if m.index not in remap:
                logger.info(
                    f"Job {safe_job}: TheDiscDB title {m.index} has no stored title row; "
                    f"dropping its mapping after the backup re-scan"
                )
                touched += 1
                continue
            new_index = remap[m.index]
            if new_index != m.index:
                touched += 1
            moved.append(replace(m, index=new_index))

        if not touched:
            return 0, None
        job.discdb_mappings_json = json.dumps([asdict(m) for m in moved])
        return touched, moved

    async def _run_ripping(self, job_id: int) -> None:
        """Execute the ripping process.

        The setup session is scoped to setup only and released *before* the
        (potentially multi-hour) rip is awaited, so a single aiosqlite connection
        is never held across the rip — that previously risked SQLITE_BUSY under
        concurrent multi-drive jobs. After setup the ``job`` ORM object is
        detached, so every post-rip transition re-fetches the row on its own
        short-lived session, and failures route through :meth:`_fail_job`.
        """
        # job_id originates from the review path param (apply_review -> _run_ripping),
        # so it is user-provided — sanitize before logging to prevent CR/LF log
        # forging (py/log-injection).
        safe_job = sanitize_log_value(job_id)
        await self._number_later_discs(job_id)
        try:
            # --- Setup: short-lived session, released before the long rip ---
            async with async_session() as session:
                job = await session.get(DiscJob, job_id)
                if not job:
                    return

                # Capture scalars the closures / rip / post-rip need; `job` is
                # detached once this block exits, so nothing downstream touches it.
                content_type = job.content_type
                drive_id = job.drive_id
                # What MakeMKV is pointed at, captured with the other scalars:
                # after a backup this is the copy (file:<dest>), for a disc-image
                # import it is the imported folder or ISO, and for a legacy row
                # (source_spec is None) it resolves back to drive_id.
                try:
                    source = DiscSource.from_job(job)
                except ValueError as e:
                    await self._fail_job(job_id, f"Cannot rip this job: {e}")
                    return
                staging_path = job.staging_path
                volume_label = job.volume_label
                detected_title = job.detected_title
                title_count = job.total_titles or 0
                output_dir = Path(staging_path)

                # Calculate total size of selected titles
                total_job_bytes = 0
                title_sizes = {}

                titles_result = await session.execute(
                    select(DiscTitle).where(DiscTitle.job_id == job_id)
                )
                disc_titles = titles_result.scalars().all()

                has_selection = any(dt.is_selected for dt in disc_titles)
                for t in disc_titles:
                    if has_selection and not t.is_selected:
                        continue

                    total_job_bytes += t.file_size_bytes
                    title_sizes[t.title_index] = t.file_size_bytes

                if not has_selection and content_type == ContentType.MOVIE and disc_titles:
                    longest = max(disc_titles, key=lambda t: t.duration_seconds or 0)
                    longest.is_selected = True
                    session.add(longest)
                    await session.commit()
                    has_selection = True

                titles_to_rip = disc_titles
                if has_selection:
                    titles_to_rip = [dt for dt in disc_titles if dt.is_selected]

                # Safety net: transition deselected PENDING titles to terminal state
                # SKIPPED titles are already terminal, leave them alone. Only a
                # deselected-but-still-PENDING title needs the safety-net nudge.
                deselected_ids = [
                    dt.id
                    for dt in disc_titles
                    if not dt.is_selected
                    and dt.state == TitleState.PENDING
                    and dt.state != TitleState.SKIPPED
                ]
                if deselected_ids:
                    async with async_session() as cleanup_session:
                        for tid in deselected_ids:
                            dt = await cleanup_session.get(DiscTitle, tid)
                            if dt and dt.state == TitleState.PENDING:
                                dt.state = TitleState.COMPLETED
                                dt.is_extra = True
                                if not dt.match_details:
                                    dt.match_details = json.dumps(
                                        {"reason": "Deselected from ripping"}
                                    )
                                logger.info(
                                    f"Job {job_id}: Safety net — title {dt.title_index} "
                                    f"deselected+PENDING → COMPLETED/extra"
                                )
                        await cleanup_session.commit()

                sorted_titles = sorted(titles_to_rip, key=lambda t: t.title_index)

                for t in disc_titles:
                    session.expunge(t)

            # Setup session released — the long rip runs with no DB connection held.

            await ws_manager.broadcast_job_update(
                job_id, JobState.RIPPING.value, current_title=1, total_titles=title_count
            )

            speed_calc = SpeedCalculator(total_job_bytes)

            _titles_marked_ripping: set[int] = set()
            _progress_lock = asyncio.Lock()
            _background_tasks: set[asyncio.Task] = set()
            _title_callbacks: list[concurrent.futures.Future] = []

            async def _wait_for_title_callbacks():
                """Let every finished title record its file before the job moves on.

                The rip can return while ``_on_title_ripped`` is still running for
                its last titles. A movie filed then has no filename to look a moved
                extra up by, and records the title as completed with no path.
                """
                pending = [asyncio.wrap_future(f) for f in _title_callbacks if not f.done()]
                _title_callbacks.clear()
                if not pending:
                    return
                _, late = await asyncio.wait(pending, timeout=30)
                if late:
                    logger.warning(
                        f"Job {safe_job}: {len(late)} title callback(s) still running "
                        f"30s after the rip; continuing without them"
                    )

            # Title complete callback — called from extractor thread
            def on_title_complete(idx: int, path: Path):
                logger.info(f"[CALLBACK] Title complete: idx={idx} path={path.name} (Job {job_id})")
                future = asyncio.run_coroutine_threadsafe(
                    self._on_title_ripped(job_id, idx, path, sorted_titles),
                    self._loop,
                )

                def _check_result(fut):
                    try:
                        fut.result(timeout=30)
                    except TimeoutError as e:
                        logger.error(
                            f"[CALLBACK] _on_title_ripped timed out for {path.name} "
                            f"(Job {job_id}): {e}"
                        )
                    except Exception as e:
                        logger.exception(
                            f"[CALLBACK] _on_title_ripped failed for "
                            f"{path.name} (Job {job_id}): {e}"
                        )

                future.add_done_callback(_check_result)
                _title_callbacks.append(future)

            # Error callback — called from extractor thread on stall
            def on_title_error(cmd_idx: int, reason: str):
                logger.warning(
                    f"[CALLBACK] Title error: cmd_idx={cmd_idx} reason={reason} (Job {job_id})"
                )
                asyncio.run_coroutine_threadsafe(
                    self._on_title_error(job_id, cmd_idx, reason, sorted_titles),
                    self._loop,
                )

            from app.services.config_service import get_config

            rip_config = await get_config()

            rip_indices = [t.title_index for t in sorted_titles]
            stall_timeout = rip_config.ripping_stall_timeout if rip_config else 120.0

            # Rip the whole disc in a single MakeMKV invocation when every title
            # is selected — one disc open instead of one per title. MakeMKV
            # re-opens and re-scans the disc on every invocation, so per-title
            # looping thrashes a disc with many titles/extras. If the single pass
            # stalls or errors and leaves titles missing, they are recovered
            # individually after the rip (one-pass + per-title fallback below).
            rip_all = len(rip_indices) == len(disc_titles)
            if rip_all:
                rip_indices = None

            # Filesystem-based progress monitor — the single source of truth for
            # per-title and overall rip progress. (MakeMKV's PRGC/PRGV robot
            # codes carry no usable per-title index, so the output-file sizes are
            # the only signal that reliably maps to a specific title.)
            async def _filesystem_progress_monitor():
                _prev_file_sizes: dict[int, int] = {}

                while True:
                    # Poll faster than a title can rip so sub-2s extras still get
                    # a visible RIPPING frame instead of flashing past unnoticed.
                    await asyncio.sleep(1.0)
                    try:
                        async with _progress_lock:
                            total_done = 0
                            current_title_num = 0
                            file_sizes: dict[int, int] = {}
                            # One listing per tick, each file attributed through
                            # title_owns_output: MakeMKV's "_tNN" suffix is
                            # optional, and a "B1.mkv" rip read as 0% for its
                            # whole length when only "*_tNN.mkv" was globbed (#958).
                            outputs = sorted(glob_media(output_dir, "*.mkv"))
                            for t in sorted_titles:
                                for mkv in outputs:
                                    if title_owns_output(t, mkv.name):
                                        file_sizes[t.id] = mkv.stat().st_size
                                        break

                            active_title_id = None
                            for t in sorted_titles:
                                if t.id not in file_sizes:
                                    continue
                                fsize = file_sizes[t.id]
                                prev = _prev_file_sizes.get(t.id, 0)
                                if fsize > prev and fsize > 0:
                                    active_title_id = t.id

                            # Only active file growth is evidence of rip progress
                            # (the heartbeat the removed PRGV progress callback used
                            # to provide). Disc-scan at the start of an 'all' pass
                            # produces no file growth, but the watchdog seeds its
                            # clock on first encounter of a RIPPING job, so no
                            # heartbeat is needed until the first write.
                            if active_title_id is not None:
                                self._note_activity(job_id)

                            for i, t in enumerate(sorted_titles):
                                if t.id not in file_sizes:
                                    continue
                                fsize = file_sizes[t.id]
                                total_done += fsize

                                if t.id == active_title_id:
                                    current_title_num = i + 1

                                    if t.id not in _titles_marked_ripping:
                                        try:
                                            async with async_session() as sess:
                                                title_db = await sess.get(DiscTitle, t.id)
                                                if title_db and title_db.state in (
                                                    TitleState.PENDING,
                                                    TitleState.RIPPING,
                                                ):
                                                    title_db.state = TitleState.RIPPING
                                                    await sess.commit()
                                                    await ws_manager.broadcast_title_update(
                                                        job_id,
                                                        title_db.id,
                                                        TitleState.RIPPING.value,
                                                        duration_seconds=title_db.duration_seconds,
                                                        file_size_bytes=title_db.file_size_bytes,
                                                        expected_size_bytes=t.file_size_bytes,
                                                        actual_size_bytes=fsize,
                                                    )
                                        except Exception:
                                            logger.debug(
                                                f"Job {safe_job}: failed to set title {t.id} "
                                                f"to RIPPING in fs monitor",
                                                exc_info=True,
                                            )
                                        _titles_marked_ripping.add(t.id)

                                    await ws_manager.broadcast_title_update(
                                        job_id,
                                        t.id,
                                        TitleState.RIPPING.value,
                                        expected_size_bytes=t.file_size_bytes,
                                        actual_size_bytes=fsize,
                                    )
                                elif (
                                    t.id in _titles_marked_ripping
                                    and active_title_id is not None
                                    and active_title_id != t.id
                                ):
                                    await self._transition_title_out_of_ripping(
                                        job_id,
                                        t.id,
                                        content_type,
                                        expected_size=t.file_size_bytes,
                                        actual_size=fsize,
                                        on_error_level=logging.DEBUG,
                                    )
                                    _titles_marked_ripping.discard(t.id)

                            _prev_file_sizes.update(file_sizes)

                        if total_job_bytes > 0:
                            pct = min((total_done / total_job_bytes) * 100, 100.0)
                            speed_calc.update(total_done)

                            try:
                                async with async_session() as prog_session:
                                    db_job = await prog_session.get(DiscJob, job_id)
                                    if db_job:
                                        db_job.progress_percent = pct
                                        await prog_session.commit()
                            except Exception:
                                logger.debug(
                                    f"Job {safe_job}: failed to update progress in DB",
                                    exc_info=True,
                                )

                            await ws_manager.broadcast_job_update(
                                job_id,
                                JobState.RIPPING.value,
                                progress=pct,
                                speed=speed_calc.speed_str,
                                eta=speed_calc.eta_seconds,
                                current_title=current_title_num or 1,
                                total_titles=len(sorted_titles),
                            )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.debug(
                            f"Job {safe_job}: filesystem progress monitor error",
                            exc_info=True,
                        )

            monitor_task = asyncio.create_task(_filesystem_progress_monitor())
            _background_tasks.add(monitor_task)
            monitor_task.add_done_callback(_background_tasks.discard)

            # Native -> scan-order map for the all-pass boundary skip-abort. Keyed
            # by MakeMKV's NATIVE title number, which is what the output filename
            # carries and which diverges from scan order on some discs (#517).
            #
            # Built only for an all-pass. A per-title pass never receives the map
            # (it drops skipped indices command-by-command instead), so computing
            # it there would only emit a collision warning about a feature that
            # was not in play for that rip.
            #
            # A collision means two titles claim the same native number (a disc
            # with output_index populated on some rows and NULL on others, where a
            # fallback title_index lands on another row's real output_index). The
            # comprehension would silently keep the last writer, and a scan index
            # missing from the values is never counted as "still ahead" -- so the
            # pass could abort with a wanted title left unripped. Drop the map
            # instead: the extractor then never aborts and the rip runs to the end.
            native_to_scan: dict[int, int] | None = None
            if rip_all:
                native_to_scan = {expected_native_index(t): t.title_index for t in sorted_titles}
                if len(native_to_scan) != len(sorted_titles):
                    logger.warning(
                        f"Job {safe_job}: native title numbers collide "
                        f"({len(native_to_scan)} distinct for {len(sorted_titles)} titles); "
                        f"boundary skip-abort disabled for this rip"
                    )
                    native_to_scan = None

            # Run extraction
            try:
                from app.core.discdb_exporter import get_makemkv_log_dir

                result = await self._extractor.rip_titles(
                    source,
                    output_dir,
                    title_indices=rip_indices,
                    title_complete_callback=on_title_complete,
                    stall_timeout=stall_timeout,
                    title_error_callback=on_title_error,
                    log_dir=get_makemkv_log_dir(job_id),
                    job_id=job_id,
                    # Lets the extractor stop the pass at the boundary of a title
                    # the user skipped (#765). None for
                    # a per-title pass (see where native_to_scan is built), which
                    # drops skipped indices command-by-command instead.
                    disc_title_map=native_to_scan,
                )
            finally:
                monitor_task.cancel()
                try:
                    await monitor_task
                except asyncio.CancelledError:
                    # Expected: the monitor task was just cancelled above.
                    pass
            await _wait_for_title_callbacks()
            # Unconditional, so ripping a job again clears an outdated note.
            await self._record_profile_note(job_id, result.profile_note)

            # User ejected the disc mid-rip. Salvage and skip both the per-title
            # fallback (the disc is gone; each retry would cost a full stall
            # timeout) and the auto-eject block below (already ejected, and
            # re-issuing would spuriously reset sentinel state). Routing runs
            # HERE, before the post-rip backfill/reconcile, because
            # reconcile_stuck_titles marks fileless titles FAILED.
            if result.aborted_for_eject:
                logger.info(
                    f"Job {safe_job}: rip stopped for disc eject; "
                    f"routing unfinished titles to review"
                )
                await self._route_unfinished_titles_after_eject(job_id)
                ejected_mid_rip = True
            else:
                ejected_mid_rip = False

            # One-pass + per-title fallback: a single 'all' pass that stalls or
            # errors leaves later titles unripped. Re-rip just the still-missing
            # selected titles individually so one bad title can't lose the rest of
            # the disc. (The fs progress monitor is restarted for that pass, so
            # live progress and the watchdog heartbeat continue; titles finalize
            # via the title-complete callback, and reconcile_stuck_titles is the
            # final safety net.)
            stall_title_list = sorted_titles
            if rip_all and not ejected_mid_rip:
                async with async_session() as chk_session:
                    missing = []
                    for t in sorted_titles:
                        db_t = await chk_session.get(DiscTitle, t.id)
                        if (
                            db_t
                            and db_t.state in (TitleState.PENDING, TitleState.RIPPING)
                            and not self._has_complete_output(output_dir, t)
                        ):
                            missing.append(t)
                # A pass that stalled and wrote nothing means the disc itself is
                # unreadable (bad region setting, unsupported protection, dead
                # drive). The per-title fallback exists to rescue the "one bad
                # title lost the rest of the disc" case, which presupposes
                # partial success; with zero output there is nothing to rescue
                # and each retry costs another full stall timeout (issue #506).
                # Both conditions are required: a pass that simply reported no
                # files without stalling has given us no evidence of an
                # unreadable disc, so it still earns a per-title retry.
                disc_unreadable = bool(result.stalled_titles) and not result.output_files
                if not missing:
                    # The single pass produced every title. 'all'-mode stall
                    # bookkeeping uses command indices that don't map to titles,
                    # so discard it — nothing actually failed.
                    if result.aborted_for_skip:
                        logger.info(
                            f"Job {safe_job}: full-disc pass stopped at a skipped "
                            f"title's boundary and nothing wanted is left to rip"
                        )
                    result.stalled_titles = None
                    result.success = True
                elif disc_unreadable:
                    # Titles are still missing, but retrying is pointless. Route
                    # every missing title to review HERE, directly by id — the
                    # generic stalled_titles loop below cannot do it: an all-pass
                    # is a single MakeMKV command, so result.stalled_titles is at
                    # most [1] no matter how many titles were selected, and that
                    # loop would route only the first. Skipping the fallback via
                    # that loop would strand the rest in reconcile_stuck_titles →
                    # FAILED, losing the region diagnosis and the manual re-rip
                    # path (which requires REVIEW).
                    logger.warning(
                        f"Job {safe_job}: single-pass rip stalled with no output; "
                        f"skipping the per-title fallback for {len(missing)} title(s) "
                        f"and routing them to review."
                    )
                    reason = result.failure_reason or STALL_FAILURE_REASON
                    for t in missing:
                        logger.warning(
                            f"Job {safe_job}: title {t.title_index} "
                            f"stalled (no output) → REVIEW (re-rippable)"
                        )
                        await self._matching.route_rip_failure_to_review(
                            job_id, t.id, "rip_stalled", reason
                        )
                    # The outcome is now fully handled: every title is in REVIEW,
                    # so the job must HOLD in REVIEW_NEEDED, not fall into the
                    # _fail_job guard below. Clear stalled_titles so the generic
                    # routing loop is a no-op (it would otherwise mis-route the
                    # first title), and mark success so the fail guard is skipped
                    # even when the rip reported success=False.
                    result.stalled_titles = None
                    result.success = True
                else:
                    if result.aborted_for_skip:
                        # The pass stopped at a skipped title with wanted titles
                        # still ahead (#765). Not a fault: rip those per title,
                        # exactly as a skip made before the rip would have.
                        logger.info(
                            f"Job {safe_job}: full-disc pass stopped for a skip, but "
                            f"{len(missing)} title(s) are still wanted; ripping them "
                            f"individually: {[t.title_index for t in missing]}"
                        )
                    else:
                        logger.warning(
                            f"Job {safe_job}: single-pass rip left {len(missing)} title(s) "
                            f"missing; re-ripping individually: "
                            f"{[t.title_index for t in missing]}"
                        )
                    # The fs monitor is the SOLE _note_activity heartbeat while a
                    # job is RIPPING, and it was cancelled when the main pass
                    # returned. Restart it for the recovery pass: without it the
                    # dashboard shows no progress, no speed and no per-title state
                    # for the whole pass, and — worse — the stale-job watchdog
                    # cancels a healthy recovery rip after timeout_ripping_seconds
                    # (default 1200s), which a single Blu-ray title routinely
                    # exceeds. Reset the clock first so the pass starts with a
                    # full window.
                    self._note_activity(job_id)
                    fallback_monitor = asyncio.create_task(_filesystem_progress_monitor())
                    _background_tasks.add(fallback_monitor)
                    fallback_monitor.add_done_callback(_background_tasks.discard)
                    try:
                        result = await self._extractor.rip_titles(
                            source,
                            output_dir,
                            title_indices=[t.title_index for t in missing],
                            title_complete_callback=on_title_complete,
                            stall_timeout=stall_timeout,
                            title_error_callback=on_title_error,
                            # Appended after the all-pass output, so rip.log shows
                            # both passes (and why the first left titles behind).
                            log_dir=get_makemkv_log_dir(job_id),
                            log_append=True,
                            job_id=job_id,
                            own_names={
                                t.suggested_filename for t in missing if t.suggested_filename
                            },
                        )
                    finally:
                        fallback_monitor.cancel()
                        try:
                            await fallback_monitor
                        except asyncio.CancelledError:
                            # Expected: the monitor task was just cancelled above.
                            pass
                    await _wait_for_title_callbacks()
                    if result.profile_note:
                        await self._record_profile_note(job_id, result.profile_note)
                    # Stall bookkeeping below now refers to the fallback's per-title
                    # command order, not the original full title list.
                    stall_title_list = missing
                    # An eject during the fallback pass sets the flag on the
                    # fallback's own result, which the check above (which ran
                    # before this pass) never saw. Route here, still ahead of
                    # the backfill/reconcile below.
                    if result.aborted_for_eject and not ejected_mid_rip:
                        logger.info(
                            f"Job {safe_job}: disc ejected during the per-title "
                            f"fallback; routing unfinished titles to review"
                        )
                        await self._route_unfinished_titles_after_eject(job_id)
                        ejected_mid_rip = True

            if not result.success and not result.stalled_titles:
                await self._fail_job(job_id, result.error_message)
                return

            # Fallback: a stalled title is a rip-level failure → REVIEW
            # (re-rippable), not FAILED, so the job holds in REVIEW_NEEDED.
            if result.stalled_titles:
                for cmd_idx in result.stalled_titles:
                    list_idx = cmd_idx - 1
                    if 0 <= list_idx < len(stall_title_list):
                        stalled_title = stall_title_list[list_idx]
                        logger.warning(
                            f"Job {safe_job}: title {stalled_title.title_index} "
                            f"stalled (fallback) → REVIEW (re-rippable)"
                        )
                        await self._matching.route_rip_failure_to_review(
                            job_id,
                            stalled_title.id,
                            "rip_stalled",
                            result.failure_reason or STALL_FAILURE_REASON,
                        )

            # Eject disc and reset sentinel state so a new disc insert is detected.
            # `ejected_mid_rip` guards the notification as well as the eject: the
            # abort path already opened the tray AND already sent its own
            # "Stopped early" ping, so re-notifying here would double-fire.
            #
            # Also gated on the source being physical: after a backup the disc
            # was already ejected (and the RIPPED event already sent) at the end
            # of the backup phase, and a disc-image import never held a drive at
            # all. Releasing here would open a tray for a disc that is not in it
            # and notify the user twice for one disc.
            if not ejected_mid_rip and source.is_physical:
                from app.core.discord_notifier import RIP_OUTCOME_COMPLETE

                await self._release_drive(job_id, drive_id, RIP_OUTCOME_COMPLETE)

            # Post-rip convergence (walk-away Phase B4): re-read the job row —
            # the locals captured at setup go stale once mid-rip identity
            # answers (B5) mutate the job, so the fresh DB values drive the
            # TV-vs-movie fork below. volume_label is deliberately NOT
            # re-read: answers set detected_title, never the label; the movie
            # organize fallback may keep the setup-time label.
            async with async_session() as session:
                job = await session.get(DiscJob, job_id)
                if not job:
                    return
                content_type = job.content_type
                detected_title = job.detected_title
                blocking_prompt = self._blocking_identity_prompt(job)

            answered_mid_convergence = False
            if blocking_prompt is not None:
                # An unanswered BLOCKING identity question (kind=name/reidentify)
                # survived to rip end → the job parks in pooled review. Recover
                # stranded titles FIRST, while the prompt is still set, so the
                # identity gate inside parks them in QUEUED (clearing the prompt
                # before reconciling would let non-TV strays leak to MATCHED).
                await self._backfill_unmatched_titles(job_id, output_dir, sorted_titles)
                await self.reconcile_stuck_titles(job_id)
                if await self._converge_identity_pending_job(job_id, blocking_prompt):
                    return
                # B5 race tolerance: the prompt was answered between the
                # post-rip read above and the convergence re-read (the
                # backfill/reconcile awaits yield the loop). Re-read the
                # corrected identity and continue down the normal post-rip
                # flow — the repeated backfill/reconcile below are idempotent.
                answered_mid_convergence = True
                async with async_session() as session:
                    job = await session.get(DiscJob, job_id)
                    if not job:
                        return
                    content_type = job.content_type
                    detected_title = job.detected_title

            if content_type == ContentType.TV:
                await self._backfill_unmatched_titles(job_id, output_dir, sorted_titles)

                # Recover any title the rip left stranded in PENDING/RIPPING (e.g. the
                # final title whose completion callback never fired) before advancing.
                await self.reconcile_stuck_titles(job_id)

                async with async_session() as session:
                    job = await session.get(DiscJob, job_id)
                    if not job:
                        return
                    logger.info(
                        f"[RIP-DONE] Job {job_id}: rip_titles returned, "
                        f"{len(result.output_files)} files produced. "
                        f"Job state={job.state.value}. Backfill complete."
                    )

                    if job.state == JobState.RIPPING:
                        succeeded = await state_machine.transition(
                            job, JobState.MATCHING, session, broadcast=False
                        )
                        if succeeded:
                            await ws_manager.broadcast_job_update(job_id, JobState.MATCHING.value)
                    else:
                        logger.info(
                            f"Job {job_id}: skipping RIPPING->MATCHING transition, "
                            f"job already in {job.state.value}"
                        )

                if answered_mid_convergence:
                    # The mid-window answer's dispatch may have raced the
                    # backfill/reconcile above (titles parked QUEUED after the
                    # answer's sweep) — sweep again. Idempotent: QUEUED-only
                    # plus the in-flight dispatch guard.
                    await self.dispatch_pending_matches(job_id)

            else:
                # Movie post-ripping flow

                # Recover any title stranded in PENDING/RIPPING (movie titles move to
                # MATCHED) so the main-feature selection below sees every ripped file.
                await self.reconcile_stuck_titles(job_id)

                # Nothing to organize and nothing held for review: the rip left
                # no file at all. Say so here, with what the staging folder
                # holds, rather than letting the organizer fail with a bare
                # "No video files found in staging directory" (#932).
                empty_rip = await self._movie_rip_left_nothing(
                    job_id, output_dir, result.output_files
                )
                if empty_rip is not None:
                    await self._fail_job(job_id, empty_rip)
                    return

                await self._finalize_ripped_movie(job_id, output_dir, volume_label, detected_title)

        except asyncio.CancelledError:
            # Who cancelled us? reconcile_and_advance records its intent before
            # calling cancel(), so a present entry means this is an INTERNAL
            # force-advance (stale-job watchdog or manual advance), not a user
            # cancel. Both bugs in #506 live here:
            #
            #   1. attribution — writing "Cancelled by user" for a watchdog
            #      timeout made the two indistinguishable in History, and told
            #      users they had cancelled a job they never touched;
            #   2. the race — cancel() only schedules CancelledError at the next
            #      await, so this handler runs *concurrently* with the reconcile
            #      pass that cancelled it. An unconditional _fail_job here beat
            #      reconcile's REVIEW_NEEDED and, because check_job_completion
            #      returns early on a terminal job, the intended outcome could
            #      never be re-derived. Users landed on a review queue that the
            #      job state locked them out of.
            #
            # So for an internal cancel we write nothing: reconcile owns the final
            # state and records its own reason (see _stamp_generic_failure_reason).
            # A genuine user cancel keeps the original behaviour — including for a
            # job that already has REVIEW titles, which must still be failable.
            cancel_reason = self._cancel_reasons.pop(job_id, None)
            if cancel_reason is not None:
                logger.info(
                    f"Job {safe_job}: rip cancelled by force-advance "
                    f"({sanitize_log_value(cancel_reason)}) — leaving the final "
                    f"state to the reconcile pass"
                )
            else:
                logger.info(f"Job {safe_job} was cancelled")
                try:
                    await self._fail_job(job_id, "Cancelled by user")
                except Exception:
                    logger.warning(
                        f"Job {safe_job}: _fail_job raised during cancellation recovery",
                        exc_info=True,
                    )
            # Re-raise so the task is actually marked cancelled (asyncio convention).
            raise
        except Exception as e:
            logger.exception(f"Error ripping job {safe_job}")
            try:
                await self._fail_job(job_id, str(e))
            except Exception:
                # Don't let a recovery failure shadow the original error above.
                logger.warning(
                    f"Job {safe_job}: _fail_job raised during error recovery",
                    exc_info=True,
                )

    async def _movie_rip_left_nothing(
        self, job_id: int, output_dir: Path, reported_files: list[Path]
    ) -> str | None:
        """The failure message when a finished movie rip left nothing to organize.

        None when the rip reported a file or staging holds a video file (the
        organizer has something to work with), or when any title is in REVIEW
        (a stalled or region-locked title the user can re-rip from there).
        """
        if reported_files or list_video_files(output_dir):
            return None
        async with async_session() as session:
            result = await session.execute(
                select(DiscTitle).where(DiscTitle.job_id == job_id, DiscTitle.is_selected)
            )
            selected = list(result.scalars().all())
        if any(t.state == TitleState.REVIEW for t in selected):
            return None
        indices = ", ".join(str(t.title_index) for t in selected) or "none"
        return (
            f"The rip finished without leaving a video file to organize "
            f"(selected title(s): {indices}): {describe_staging_contents(output_dir)}. "
            f"{RIP_LOG_HINT}"
        )

    async def _fail_job(self, job_id: int, error_message: str | None) -> None:
        """Fail a job on its own short-lived session.

        Lets the ripping error paths fail a job without depending on a session
        that may already be closed or a detached ``job`` ORM object.
        """
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if job:
                await state_machine.transition_to_failed(
                    job, session, error_message=error_message or "Ripping failed"
                )

    async def _finalize_ripped_movie(
        self,
        job_id: int,
        output_dir: Path,
        volume_label: str,
        detected_title: str | None,
        *,
        import_files: bool = False,
    ) -> None:
        """Run the movie tail of a finished rip: feature resolution → organize.

        Shared by the rip-end movie branch of ``_run_ripping``, the post-rip
        identity-answer path (``_resume_movie_post_rip``, walk-away B5), and the
        movie branch of ``identify_from_staging`` so they can't diverge.
        Multi-title discs go through TheDiscDB-MainMovie / feature-vs-extras
        resolution (possibly parking in review); otherwise the job organizes and
        completes. Title state is not a gate here: the completion loop finishes
        every non-terminal title, including ones an identity answer released to
        MATCHED or left QUEUED.

        ``import_files`` marks an import of existing MKVs: ``output_dir`` is then
        the user's own folder, so the organize is driven by the job's titles (the
        selected feature plus the other titles as extras) instead of by scanning
        the folder. Imports also honour ``destination_mode`` (#676).
        """
        safe_job = sanitize_log_value(job_id)
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                return

            titles_result = await session.execute(
                select(DiscTitle).where(DiscTitle.job_id == job_id)
            )
            all_titles = titles_result.scalars().all()
            if await self._hold_disc_of_several_films(job, job_id, all_titles, session):
                return
            # Another film is never this one's feature or extra (#1012).
            ripped_titles = [t for t in all_titles if t.is_selected and not has_own_film(t)]

            if len(ripped_titles) > 1:
                sent_to_review = await self._resolve_multi_title_movie(
                    job, job_id, ripped_titles, session
                )
                if sent_to_review:
                    return

            if await self._hold_movie_for_always_review(job, job_id, ripped_titles, session):
                return

            # Single title flow (Standard Movie). Commit ORGANIZING and
            # release the session before the blocking organize so no DB
            # connection is held across it (mirrors the rip itself).
            job.state = JobState.ORGANIZING
            # An edition chosen in review before the title had been ripped is
            # persisted on the title; this path is where that rip finishes, so it
            # has to carry the edition through or the choice is silently dropped.
            # Read it off the title actually being organized. `ripped_titles` was
            # filtered by is_selected at query time, but on a multi-cut disc
            # `_resolve_multi_title_movie` narrows the selection by mutating
            # is_selected in place and then returns False to fall through here, so
            # the list can still hold deselected entries and index 0 is just DB order.
            _selected = next((t for t in ripped_titles if t.is_selected), None)
            if _selected is None and ripped_titles:
                _selected = ripped_titles[0]
            _edition = _selected.edition if _selected else None
            _selected_id = _selected.id if _selected else None
            # Read identity while the session is still open; the organize below
            # runs after it closes, so `job` is no longer usable there.
            _film = film_for(job, _selected)
            # Extras discarded under extras_policy "skip" carry the policy's own
            # marker (`_apply_movie_extras_policy`); their rips stay in staging
            # rather than being swept into Extras/ by the organizer's folder scan
            # (#773). The marker, not COMPLETED, is the signal: an extra left
            # COMPLETED by an earlier pass is no skip decision.
            _move_extras = not any(_is_policy_skipped_extra(t) for t in ripped_titles)
            # A choice already recorded on the title wins; otherwise the configured
            # default applies. "ask" (the default default) parks a conflict in review.
            _conflict = await _movie_conflict_strategy(
                _selected.conflict_resolution if _selected else None
            )
            # None for library mode, which covers every disc rip.
            _lib_path = _library_path_for_job(job, "movie")
            # The organizer files exactly the title chosen above. Left to its folder
            # scan it takes the LARGEST MKV, which on a disc of similar-length
            # tracks is not the one the feature pick (by duration/runtime) chose,
            # so the feature went to Extras/ and an extra became the movie (#814).
            # The folder stays the fallback for a title with no file on record.
            _main_file: Path | None = None
            if _selected and _selected.output_filename:
                _candidate = Path(_selected.output_filename)
                if import_files or _candidate.exists():
                    _main_file = _candidate
            _extra_files: list[Path] | None = None
            if import_files:
                _extra_files = [
                    Path(t.output_filename)
                    for t in ripped_titles
                    if t.output_filename and t is not _selected
                ]
            elif any(has_own_film(t) for t in all_titles):
                # Another film's rip may still be in staging (the library's copy was
                # kept). The folder scan would file it as an extra of this film (#1012).
                _extra_files = [
                    Path(t.output_filename)
                    for t in all_titles
                    if t.output_filename
                    and t.is_extra
                    and t.state == TitleState.REVIEW
                    and not has_own_film(t)
                ]
            # Every title: the folder scan also files extras an earlier pass deselected.
            _extra_names = extra_names_by_file(job, all_titles)
            await session.commit()

        await ws_manager.broadcast_job_update(job_id, JobState.ORGANIZING.value)

        if _lib_path is None and _extra_files is None:
            organize_result = await asyncio.to_thread(
                movie_organizer.organize,
                _main_file or output_dir,
                volume_label,
                _film.title,
                _film.year,
                tmdb_id=_film.tmdb_id,
                edition=_edition,
                already_clean=_film.canonical,
                conflict_resolution=_conflict,
                move_extras=_move_extras,
                extra_names=_extra_names,
            )
        else:
            organize_result = await asyncio.to_thread(
                organize_movie,
                _main_file or output_dir,
                _film.title,
                _film.year,
                _lib_path,
                move_extras=_move_extras,
                extra_names=_extra_names,
                conflict_resolution=_conflict,
                tmdb_id=_film.tmdb_id,
                edition=_edition,
                already_clean=_film.canonical,
                extra_files=_extra_files,
            )

        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                return

            if organize_result.get("skipped"):
                # "skip" keeps the library copy and leaves the rip in staging. It
                # reports success with main_file=None, so it must not reach the
                # organized branch below, which would write "None" into final_path
                # and organized_to (mirrors apply_review).
                titles_result = await session.execute(
                    select(DiscTitle).where(DiscTitle.job_id == job_id)
                )
                for t in titles_result.scalars().all():
                    if t.state not in (TitleState.COMPLETED, TitleState.FAILED):
                        t.state = TitleState.FAILED
                        t.match_details = _merge_match_details(
                            t.match_details,
                            {"reason": "Skipped: file already exists in library"},
                        )
                        session.add(t)
                job.progress_percent = 100.0
                job.error_message = None
                await state_machine.transition_to_completed(job, session)
                logger.info(
                    f"Job {safe_job}: kept the existing library file; the new copy stays "
                    f"where it was, in {output_dir}"
                )
            elif organize_result.get("error_code") == "FILE_EXISTS":
                # Park in review rather than failing, so MovieConflictNotice can offer
                # Replace / Keep both. The reason goes on the title being organized,
                # which is the one apply_review resolves.
                selected = await session.get(DiscTitle, _selected_id) if _selected_id else None
                if selected is not None:
                    selected.state = TitleState.REVIEW
                    selected.match_details = _merge_match_details(
                        selected.match_details,
                        {"error": "file_exists", "message": str(organize_result["error"])},
                    )
                    session.add(selected)
                await state_machine.transition_to_review(
                    job, session, reason="File already exists in library"
                )
                logger.warning(
                    f"Job {safe_job}: organization conflict, waiting for review: "
                    f"{organize_result['error']}"
                )
            elif organize_result["success"]:
                job.final_path = str(organize_result["main_file"])
                job.progress_percent = 100.0

                extras_mapping = organize_result.get("extras_mapping", {})

                titles_result = await session.execute(
                    select(DiscTitle).where(DiscTitle.job_id == job_id)
                )
                for t in titles_result.scalars().all():
                    if t.state not in (
                        TitleState.COMPLETED,
                        TitleState.FAILED,
                        TitleState.SKIPPED,
                    ):
                        t.state = TitleState.COMPLETED
                        t.organized_from = t.output_filename
                        output_basename = (
                            Path(t.output_filename).name if t.output_filename else None
                        )
                        if output_basename and output_basename in extras_mapping:
                            t.organized_to = str(extras_mapping[output_basename])
                            t.is_extra = True
                        elif _selected_id is None or t.id == _selected_id:
                            t.organized_to = str(organize_result.get("main_file") or "")
                        # Anything else was not moved: it must not be recorded as
                        # having been filed at the feature's path (#814).
                        session.add(t)
                        await ws_manager.broadcast_title_update(
                            job_id,
                            t.id,
                            TitleState.COMPLETED.value,
                            organized_from=t.organized_from,
                            organized_to=t.organized_to,
                        )
                await session.commit()

                await state_machine.transition_to_completed(job, session)
                logger.info(f"Job {safe_job} completed: {organize_result['main_file']}")
            else:
                await state_machine.transition_to_failed(
                    job,
                    session,
                    error_message=organize_result["error"],
                )

    async def _converge_identity_pending_job(self, job_id: int, prompt: dict) -> bool:
        """Park a rip-finished job whose identity question is still open in review.

        Walk-away Phase B4: the non-blocking identity CTA converts into the
        blocking pooled-review payload at rip end — ``review_reason`` carries
        the prompt's reason verbatim (preserving the frontend literal
        contracts: "label unreadable", "merged without separators",
        candidates_json-driven modals) and ``identity_prompt_json`` is cleared
        in the same commit. Parked QUEUED titles stay QUEUED (active in
        ``check_job_completion``); the review flow and the answer endpoints
        (B5) own them. The Phase A transcript prewarmer fires automatically via
        the state machine's ``on_transition`` observer — no explicit kickoff.

        Returns True when the rip-end flow should stop here (job parked in
        review, already out of RIPPING, or gone). Returns False when the
        prompt was ANSWERED between the caller's post-rip prompt read and this
        re-read (B5 race tolerance — the backfill/reconcile awaits in between
        yield the event loop): the caller then falls through to the normal
        post-rip flow with the corrected identity instead of parking an
        answered job behind a stale question.
        """
        safe_job = sanitize_log_value(job_id)
        reason = prompt.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            reason = _FALLBACK_IDENTITY_REVIEW_REASON
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if not job:
                return True
            if job.state != JobState.RIPPING:
                # e.g. every title stalled → route_rip_failure_to_review already
                # parked the job in REVIEW_NEEDED with its own reason. Leave the
                # prompt in place — the review flow / answer endpoints own it.
                logger.info(
                    f"Job {safe_job}: skipping identity convergence — job already in "
                    f"{job.state.value}"
                )
                return True
            if self._blocking_identity_prompt(job) is None:
                # Answered (or otherwise no longer blocking) on the fresh row.
                logger.info(
                    f"Job {safe_job}: identity prompt answered mid-convergence — "
                    f"skipping review park"
                )
                return False
            job.identity_prompt_json = None
            succeeded = await state_machine.transition_to_review(
                job, session, reason=reason, broadcast=False
            )
        if succeeded:
            # "" deliberately: the enumerated-WS clear pattern ("" clears the
            # field on the frontend merge; None means "unchanged").
            await ws_manager.broadcast_job_update(
                job_id,
                JobState.REVIEW_NEEDED.value,
                review_reason=reason,
                identity_prompt_json="",
            )
            logger.info(
                f"Job {safe_job}: rip finished with unanswered identity prompt "
                f"(kind={sanitize_log_value(prompt.get('kind'))}) → REVIEW_NEEDED"
            )
        return True

    async def _hold_disc_of_several_films(
        self, job: DiscJob, job_id: int, disc_titles: list[DiscTitle], session
    ) -> bool:
        """Park a ripped disc that holds more than one film in review (#1012).

        Such a disc is never filed unseen: TMDB runtimes are not good enough to prove
        which title is which film. The feature-by-runtime pick is not used either, as
        it calls the second film an extra. Extras still follow ``extras_policy``, except
        that "keep" holds them, or the review's Select would delete them.

        Returns True when the job was parked (caller stops).
        """
        from app.services.config_service import get_config

        waiting = [
            t
            for t in disc_titles
            if t.output_filename
            and not t.organized_to
            and t.matched_episode != "skip"
            and t.state not in (TitleState.FAILED, TitleState.SKIPPED)
        ]
        names = next((listed_films(t) for t in waiting if listed_films(t)), [])
        if not names and not any(has_own_film(t) for t in waiting):
            return False

        of_the_job = [t for t in waiting if not has_own_film(t)]
        features = [t for t in of_the_job if listed_films(t)] or [
            t for t in of_the_job if not t.is_extra
        ]
        extras = [t for t in of_the_job if t not in features]
        for t in extras:
            t.is_extra = True
            t.is_selected = False
            session.add(t)
        policy = "skip" if (await get_config()).extras_policy == "skip" else "ask"
        await self._apply_movie_extras_policy(
            job, job_id, extras, policy, session, needs_review=True
        )

        if names:
            listed = ", ".join(names)
            reason = (
                f"This disc's name lists {len(names)} films: {listed}. "
                "Check each title, then file them."
            )
        else:
            reason = "This disc holds more than one film. Check each title, then file them."
        await state_machine.transition_to_review(job, session, reason=reason, broadcast=False)
        await ws_manager.broadcast_job_update(
            job_id, JobState.REVIEW_NEEDED.value, review_reason=reason
        )
        logger.info(
            f"Job {sanitize_log_value(job_id)}: several films on this disc, waiting for review "
            f"(titles {[t.title_index for t in waiting if t not in extras]})"
        )
        return True

    async def _resolve_multi_title_movie(
        self,
        job: DiscJob,
        job_id: int,
        ripped_titles: list[DiscTitle],
        session,
    ) -> bool:
        """Decide what to do when a movie rip produced more than one title.

        Prefers a TheDiscDB ``MainMovie`` tag; otherwise distinguishes the real
        feature from long bonus tracks via the movie's TMDB runtime (with a
        duration/bitrate fallback). Tags non-feature titles as extras. Only
        genuinely competing features (alternate cuts / obfuscation playlists)
        require a review.

        The extras then follow ``extras_policy`` (#773): "keep" leaves them for the
        organizer's ``Extras/``, "skip" completes them unorganized, and "ask"
        parks the disc in review with each extra awaiting a keep/discard choice.

        Returns True when the job was sent to REVIEW_NEEDED (caller should stop).
        """
        from app.core.analyst import MainFeatureDecision
        from app.services.config_service import get_config

        # job_id reaches this method from the /jobs/{job_id}/... review path param
        # (apply_review -> _run_ripping), so it is user-provided — sanitize before
        # logging to prevent CR/LF log forging (py/log-injection).
        safe_job = sanitize_log_value(job_id)
        config = await get_config()
        extras_policy = config.extras_policy
        discdb_maps = self._matching.get_discdb_mappings(job_id)
        main_movie_idx = next((m.index for m in discdb_maps if m.title_type == "MainMovie"), None)
        if main_movie_idx is not None:
            for dt in ripped_titles:
                dt.is_selected = dt.title_index == main_movie_idx
                dt.is_extra = dt.title_index != main_movie_idx
                session.add(dt)
            await session.commit()
            logger.info(
                f"Job {safe_job}: TheDiscDB auto-selected MainMovie "
                f"title index {main_movie_idx}, skipping review"
            )
            extras = [dt for dt in ripped_titles if dt.is_extra]
            return await self._apply_movie_extras_policy(
                job, job_id, extras, extras_policy, session, needs_review=False
            )

        decision = await self._resolve_movie_feature(job, ripped_titles)

        # TheDiscDB knows the picked title as bonus content (Extra, Featurette,
        # Trailer, ...) and tagged no feature on the disc: a bonus disc, which
        # takes the same review as one the movie's runtime gives away (#813).
        # An untyped title ("") says nothing either way, so it stays the feature.
        picked_type = next(
            (m.title_type for m in discdb_maps if m.index == decision.feature_index), ""
        )
        if decision.feature_index is not None and picked_type not in ("", "Episode"):
            decision = MainFeatureDecision(
                feature_index=None,
                candidate_indices=[t.title_index for t in ripped_titles],
                needs_review=True,
                no_feature=True,
                review_reason=(
                    f"TheDiscDB lists no main movie on this disc, and its longest title as "
                    f"bonus content ({picked_type}). This looks like a bonus disc: "
                    "file every title as an extra, or select the feature if it is here."
                ),
            )

        for dt in ripped_titles:
            if dt.title_index in decision.extra_indices:
                # Extras are never the selected feature, in either path: deselected so
                # the version picker (review) and downstream state stay consistent.
                dt.is_extra = True
                dt.is_selected = False
                session.add(dt)
        await session.commit()

        extras = [dt for dt in ripped_titles if dt.title_index in decision.extra_indices]
        if extras_policy == "skip" and config.always_review:
            # A feature-length "extra" can be a second film (#1012), and the reviewer
            # asked to see every disc: hold it instead of dropping it unseen.
            floor = config.analyst_movie_min_duration
            long_extras = [dt for dt in extras if (dt.duration_seconds or 0) >= floor]
            await self._apply_movie_extras_policy(
                job, job_id, long_extras, "ask", session, needs_review=True
            )
            extras = [dt for dt in extras if dt not in long_extras]
        if await self._apply_movie_extras_policy(
            job, job_id, extras, extras_policy, session, needs_review=decision.needs_review
        ):
            return True

        if decision.needs_review:
            reason = (
                decision.review_reason
                or "Multiple feature-length titles found. Please select the correct version."
            )
            await state_machine.transition_to_review(job, session, reason=reason, broadcast=False)
            await ws_manager.broadcast_job_update(
                job_id, JobState.REVIEW_NEEDED.value, error=reason
            )
            logger.info(
                f"Job {safe_job}: {len(decision.candidate_indices)} feature candidates "
                f"{decision.candidate_indices} ripped — waiting for user selection."
            )
            return True

        logger.info(
            f"Job {safe_job}: auto-selected feature title {decision.feature_index}; "
            f"tagged {decision.extra_indices} as extras (no review)."
        )
        return False

    async def _apply_movie_extras_policy(
        self,
        job: DiscJob,
        job_id: int,
        extras: list[DiscTitle],
        extras_policy: str,
        session,
        *,
        needs_review: bool,
    ) -> bool:
        """Settle a movie disc's non-feature titles per ``extras_policy`` (#773).

        Mirrors ``MatchingCoordinator._handle_extras`` for TV: "skip" completes an
        extra without organizing it (the rip stays in staging, like a skipped TV
        extra), "ask" holds it in REVIEW so the reviewer keeps or discards it, and
        "keep" leaves it for the organizer to file under ``Extras/``. Only titles
        already ruled out as the feature reach here, so no policy can drop a cut.

        Returns True when this parked the job in review itself (an "ask" disc whose
        feature was otherwise settled). A disc that already needs a version pick
        is parked by the caller with its own reason.
        """
        if extras_policy not in ("skip", "ask") or not extras:
            return False

        skip = extras_policy == "skip"
        state = TitleState.COMPLETED if skip else TitleState.REVIEW
        marker = {
            "auto_sorted": "extras",
            "action": "skipped" if skip else "review",
            "reason": "Not the main feature",
        }
        for dt in extras:
            dt.state = state
            dt.is_extra = True
            # Merged, not replaced, so earlier context (e.g. TheDiscDB's) survives.
            dt.match_details = _merge_match_details(dt.match_details, marker)
            session.add(dt)
        await session.commit()
        for dt in extras:
            await ws_manager.broadcast_title_update(
                job_id, dt.id, state.value, is_extra=True, match_details=dt.match_details
            )
        safe_job = sanitize_log_value(job_id)
        logger.info(
            f"Job {safe_job}: extras policy '{extras_policy}' applied to "
            f"{len(extras)} non-feature title(s) {[dt.title_index for dt in extras]}"
        )

        if skip or needs_review:
            return False
        reason = MOVIE_EXTRAS_REVIEW_REASON
        await state_machine.transition_to_review(job, session, reason=reason, broadcast=False)
        await ws_manager.broadcast_job_update(job_id, JobState.REVIEW_NEEDED.value, error=reason)
        return True

    async def _hold_movie_for_always_review(
        self,
        job: DiscJob,
        job_id: int,
        ripped_titles: list[DiscTitle],
        session,
    ) -> bool:
        """Park a settled movie disc in review when ``always_review`` is on (#937).

        Also when the film was ripped only because MakeMKV picked it among scrambled
        copies (#1009): a wrong pick looks right until someone watches it.

        The TV twin of this gate lives in ``check_job_completion``, which a movie
        never reaches: disc rips, post-rip identity answers and imports all end in
        ``_finalize_ripped_movie``. Runs after feature resolution, so the review
        opens with the machine's pick already selected.

        Extras the "keep" policy left MATCHED are moved to the held state (is_extra
        + REVIEW) that "ask" uses. The review's Select deletes every other rip that
        is not held, so without this, confirming the feature would delete the
        extras "keep" promised to file; held, they are kept unless discarded.

        Returns True when the job was parked (caller stops).
        """
        from app.services.config_service import get_config

        feature = next((t for t in ripped_titles if t.is_selected), None)
        decoys = _details(feature).get(DECOYS_MARKER) if feature else None
        if not decoys and not (await get_config()).always_review:
            return False
        if feature is None and ripped_titles:
            # Same fallback _finalize_ripped_movie organizes with. Used only for the
            # guard below and the log line; the reviewer's Select picks the feature.
            feature = ripped_titles[0]
        # Same idea as the TV gate's has_matched: only hold a disc that still has
        # a file waiting to be organized, or the review page could not finish it.
        if (
            feature is None
            or not feature.output_filename
            or feature.state in (TitleState.COMPLETED, TitleState.FAILED)
        ):
            return False

        held = [
            t
            for t in ripped_titles
            if t is not feature
            and t.is_extra
            and t.output_filename
            and t.state not in (TitleState.COMPLETED, TitleState.FAILED, TitleState.REVIEW)
        ]
        # The extras' hold and the job's REVIEW_NEEDED land in ONE commit (the
        # transition commits the session). Holding first and committing apart
        # would leave held extras on a job that never parked if the transition
        # were refused; transitioning first would, after a crash in between,
        # leave a parked job whose unheld extras the review's Select deletes.
        prior = [(dt, dt.state, dt.match_details) for dt in held]
        prior_reason = job.review_reason
        marker = {"auto_sorted": "extras", "action": "review", "reason": "Not the main feature"}
        for dt in held:
            dt.state = TitleState.REVIEW
            dt.match_details = _merge_match_details(dt.match_details, marker)
            session.add(dt)

        reason = makemkv_pick_reason(decoys) if decoys else MOVIE_ALWAYS_REVIEW_REASON
        succeeded = await state_machine.transition_to_review(
            job, session, reason=reason, broadcast=False
        )
        if not succeeded:
            # Refused before any commit: undo the in-memory hold (and the reason
            # transition_to_review set) so the organize that follows sees the
            # titles exactly as they were.
            for dt, state, details in prior:
                dt.state = state
                dt.match_details = details
                session.add(dt)
            job.review_reason = prior_reason
            logger.warning(
                f"Job {sanitize_log_value(job_id)}: always_review hold refused from "
                f"{job.state.value}; organizing without review"
            )
            return False

        for dt in held:
            await ws_manager.broadcast_title_update(
                job_id, dt.id, dt.state.value, is_extra=True, match_details=dt.match_details
            )
        await ws_manager.broadcast_job_update(
            job_id, JobState.REVIEW_NEEDED.value, review_reason=reason
        )
        logger.info(
            f"Job {sanitize_log_value(job_id)}: always_review enabled, holding movie "
            f"(feature title {feature.title_index}, {len(held)} extra(s) held)"
        )
        return True

    async def _resolve_movie_feature(self, job: DiscJob, ripped_titles: list[DiscTitle]):
        """Decide which ripped title is the movie's main feature.

        Uses the movie's TMDB runtime (when available) plus a duration/bitrate
        fallback so long bonus tracks aren't mistaken for the feature. Returns a
        ``MainFeatureDecision`` (see ``select_movie_main_feature``).
        """
        from app.core.analyst import TitleInfo, select_movie_main_feature
        from app.matcher.tmdb_client import fetch_movie_runtime
        from app.services.config_service import get_config

        config = await get_config()

        runtime = None
        if job.tmdb_id and config.tmdb_api_key:
            try:
                runtime = await asyncio.to_thread(
                    fetch_movie_runtime, str(job.tmdb_id), config.tmdb_api_key
                )
            except Exception as e:
                logger.warning(f"Job {job.id}: movie runtime lookup failed: {e}", exc_info=True)

        infos = [
            TitleInfo(
                index=t.title_index,
                duration_seconds=t.duration_seconds or 0,
                size_bytes=t.file_size_bytes or 0,
                chapter_count=t.chapter_count or 0,
            )
            for t in ripped_titles
        ]
        return select_movie_main_feature(
            infos, runtime, min_feature_duration=config.analyst_movie_min_duration
        )

    @staticmethod
    def _identity_pending(job: DiscJob | None) -> bool:
        """True when the job carries an unanswered BLOCKING identity question.

        Walk-away Phase B: ``identity_prompt_json`` is set when a disc rips
        first with an open identity question, but only kinds that mean "no
        confirmed show identity" park titles (``name``/``reidentify``, plus
        malformed prompts — fail closed). ``kind="season"`` is a shortcut CTA:
        the show identity IS confirmed and cross-season matching handles the
        unknown season, so its titles dispatch normally. Parking them would
        hang the job permanently — QUEUED titles refresh the MATCHING
        watchdog clock forever with no timeout and nothing ever dispatching.
        Matching without a confirmed show identity, by contrast, would burn
        ASR against the wrong (or no) reference corpus.
        """
        return JobManager._blocking_identity_prompt(job) is not None

    @staticmethod
    def _blocking_identity_prompt(job: DiscJob | None) -> dict | None:
        """Parse ``identity_prompt_json``; return the prompt only when it BLOCKS.

        Prompt-kind semantics (walk-away Phase B): ``kind="season"`` is
        non-blocking — the show identity is known and cross-season matching
        proceeds, so the CTA is just a shortcut — and returns None here, same
        as no prompt at all. ``kind="name"``/``"reidentify"`` mean there is no
        confirmed show identity, so they block. Malformed JSON or an
        unrecognized kind also blocks (fail closed, with a warning): a prompt
        we can't interpret must not let the job advance as if identity were
        confirmed.

        ``_identity_pending`` (the mid-rip QUEUED-parking gate) delegates
        here, so the parking gates and the rip-end convergence can never
        disagree about which prompts block.
        """
        if job is None or job.identity_prompt_json is None:
            return None
        try:
            prompt = json.loads(job.identity_prompt_json)
        except (json.JSONDecodeError, TypeError):
            prompt = None
        if not isinstance(prompt, dict):
            logger.warning(
                f"Job {job.id}: malformed identity_prompt_json "
                f"({sanitize_log_value(job.identity_prompt_json)!r}) — treating as blocking"
            )
            return {"kind": "unknown", "reason": _FALLBACK_IDENTITY_REVIEW_REASON}
        if prompt.get("kind") == "season":
            return None
        if prompt.get("kind") not in BLOCKING_KINDS:
            # Unrecognized kind (newer writer?) — fail closed, but say so.
            logger.warning(
                f"Job {job.id}: unrecognized identity prompt kind "
                f"{prompt.get('kind')!r} — treating as blocking"
            )
        return prompt

    async def _on_title_ripped(
        self, job_id: int, rip_index: int, path: Path, sorted_titles: list[DiscTitle]
    ) -> None:
        """Handle completion of a single title rip."""
        async with async_session() as session:
            title = await resolve_title_from_filename(
                path, sorted_titles, rip_index, job_id, session
            )
            if not title:
                return

            if title.state == TitleState.SKIPPED:
                # Mid-"all"-pass skip: MakeMKV wrote this title before we could
                # drop it. Best-effort: delete the file and do not match it.
                # title_index and strerror derive from the disc scan, so sanitize
                # them inline before logging (py/log-injection), matching this
                # file's established sanitize_log_value pattern.
                try:
                    path.unlink(missing_ok=True)
                    logger.info(
                        f"Job {sanitize_log_value(job_id)}: title "
                        f"{sanitize_log_value(title.title_index)} skipped by user, "
                        f"deleted its ripped file"
                    )
                except OSError as e:
                    logger.warning(
                        f"Job {sanitize_log_value(job_id)}: could not delete skipped "
                        f"file for title {sanitize_log_value(title.title_index)}: "
                        f"{sanitize_log_value(e.strerror)}"
                    )
                await self._finalization.check_job_completion(session, job_id)
                return

            title.output_filename = str(path)
            self._matching.note_rip_output_complete(job_id, path)

            job = await session.get(DiscJob, job_id)
            is_tv = job is not None and job.content_type == ContentType.TV
            # Identity gate (walk-away Phase B): with an unanswered identity
            # prompt, EVERY content type parks in QUEUED — an unknown-type job
            # must not fall into the non-TV → MATCHED branch below (that would
            # mark titles matched with no identity). dispatch_pending_matches
            # releases the parked titles once the prompt is answered.
            identity_pending = self._identity_pending(job)
            if title.state in (TitleState.PENDING, TitleState.RIPPING):
                if is_tv or identity_pending:
                    # Enqueued for matching → QUEUED; the QUEUED→MATCHING flip
                    # happens in match_single_file once a slot is acquired.
                    title.state = TitleState.QUEUED
                else:
                    title.state = TitleState.MATCHED

            session.add(title)
            await session.commit()
            await ws_manager.broadcast_title_update(
                job_id,
                title.id,
                title.state.value,
                duration_seconds=title.duration_seconds,
                file_size_bytes=title.file_size_bytes,
                output_filename=str(path),
            )

            logger.info(
                f"Title detected: {path.name} → title_index={title.title_index} "
                f"(Title {title.id}, Job {job_id}) — queuing for matching"
            )
            title_id = title.id

        if identity_pending:
            logger.info(
                f"Job {job_id}: identity prompt pending — title {title_id} held in QUEUED "
                f"(matching deferred until the identity question is answered)"
            )
            return

        if is_tv:
            await self._dispatch_title_match(job_id, title_id, path)

    async def _dispatch_title_match(self, job_id: int, title_id: int, file_path: Path) -> bool:
        """Run the standard per-title match dispatch for a ripped file.

        Shared by ``_on_title_ripped``, ``reconcile_stuck_titles``, and
        ``dispatch_pending_matches`` so the sites can't diverge: dispatches a
        ``match_single_file`` task with the standard done callback. (DiscDB
        episode assignment is no longer a pre-dispatch step; under ASR-preferred
        precedence it runs only as a low-confidence fallback inside
        ``_match_single_file_inner``.) Owns its session — match tasks must own
        their own sessions.

        Skips a title that already has a live match task (see
        ``_inflight_match_dispatch``), making repeat dispatch safe. Returns
        True when a match task was dispatched, False when skipped (in-flight,
        or title vanished).

        TOCTOU note: the membership check and ``add`` are separated by NO
        awaits — both run in a single event-loop turn, so they are effectively
        atomic on asyncio's single-threaded event loop.  Any early-return path
        that does NOT ultimately spawn a ``create_task`` must ``discard`` the
        sentinel so a subsequent legitimate dispatch is not permanently blocked.
        """
        if title_id in self._inflight_match_dispatch:
            logger.debug(
                f"Job {job_id}: title {title_id} already has a live match task — skipping dispatch"
            )
            return False
        # Claim the slot immediately — no awaits between here and the check
        # above so the claim is atomic on the single event loop.  All paths
        # that don't reach create_task must discard the sentinel.
        self._inflight_match_dispatch.add(title_id)

        from app.services.config_service import get_config

        try:
            config = await get_config()
            async with async_session() as session:
                title = await session.get(DiscTitle, title_id)
                if title is None:
                    logger.warning(
                        f"Job {sanitize_log_value(job_id)}: title "
                        f"{sanitize_log_value(title_id)} vanished before match dispatch"
                    )
                    self._inflight_match_dispatch.discard(title_id)
                    return False
                groups = episode_chapter_groups(title, config)
        except Exception:
            self._inflight_match_dispatch.discard(title_id)
            raise

        # ASR-preferred precedence: always run audio matching. A DiscDB episode
        # mapping (disc order, not aired order) is applied only as a low-confidence
        # fallback inside _match_single_file_inner.
        # match_single_file self-tags the job log context.
        if groups:
            self._splitting.add(title_id)
            work = self._split_or_match(job_id, title_id, file_path, groups)
        else:
            work = self._matching.match_single_file(job_id, title_id, file_path)
        task = asyncio.create_task(work)
        self._match_tasks[title_id] = task
        task.add_done_callback(
            lambda t, jid=job_id, tid=title_id: self._on_match_dispatch_done(t, jid, tid)
        )
        return True

    async def _split_or_match(
        self, job_id: int, title_id: int, file_path: Path, groups: list[tuple[int, int]]
    ) -> None:
        """Split a title of joined episodes into one title each, held for review.

        Chapters that turn out not to be episodes leave the title whole: matched
        as usual, or held for review when it is too long to be one episode.
        The episodes are not matched: their order on the disc suggests their
        numbers, and a person confirms those.
        """
        from app.services.config_service import get_config

        with job_log_context(job_id):
            config = await get_config()
            ready = await self._matching._wait_for_file_ready(file_path, title_id, job_id)
            if await self._matching._handle_file_wait_result(ready, job_id, title_id, file_path):
                return
            self._note_activity(job_id)
            error = None
            parts = []
            stop = threading.Event()
            try:
                parts = await asyncio.to_thread(
                    split_episodes,
                    file_path,
                    groups,
                    min_seconds=config.analyst_tv_min_duration,
                    max_seconds=config.analyst_tv_max_duration,
                    max_spread=config.analyst_tv_duration_variance,
                    stop=stop,
                )
            except asyncio.CancelledError:
                stop.set()  # the thread runs on, and must not leave its parts
                raise
            except SplitError as e:
                error = (
                    f"This title holds {len(groups)} episodes, but splitting it failed: {e}. "
                    'Press "Re-match all" to try again.'
                )
                logger.error(
                    f"Job {sanitize_log_value(job_id)}: could not split {sanitize_log_value(file_path.name)}: {sanitize_log_value(e)}"
                )
            self._note_activity(job_id)
            async with async_session() as session:
                job = await session.get(DiscJob, job_id)
                title = await session.get(DiscTitle, title_id)
                # The disc can be renamed, or the title discarded, during the split.
                if (
                    job is None
                    or title is None
                    or job.state in TERMINAL_JOB_STATES
                    or job.content_type != ContentType.TV
                    or title.state != TitleState.QUEUED
                ):
                    if parts:
                        shutil.rmtree(parts[0].path.parent, ignore_errors=True)
                    return
                too_long = title.duration_seconds >= config.analyst_joined_episodes_min_duration
                if not parts and error is None and too_long:
                    error = (
                        "This title is too long for one episode, and its chapters are not "
                        f"alike enough to split it. {WHOLE_TITLE_HELP}"
                    )
                rows = [title]
                if error is not None:
                    title.state = TitleState.REVIEW
                    title.match_details = json.dumps(
                        {"reason": error, "forced_review": True, "split_failed": True}
                    )
                elif not parts:
                    rows = []
                else:
                    rows = await self._store_episode_parts(session, job, title, parts, config)
                await session.commit()
                if parts:
                    file_path.unlink(missing_ok=True)
                    logger.info(
                        f"Job {sanitize_log_value(job_id)}: split {sanitize_log_value(file_path.name)} into {len(parts)} episodes "
                        f"({sanitize_log_value(rows[0].matched_episode or 'unnumbered')} on)"
                    )
                    titles = await session.execute(
                        select(DiscTitle)
                        .where(DiscTitle.job_id == job_id)
                        .order_by(DiscTitle.title_index)
                    )
                    await ws_manager.broadcast_titles_discovered(
                        job_id,
                        build_title_list(titles.scalars().all(), include_video_resolution=True),
                        content_type=job.content_type.value,
                        detected_title=job.detected_title,
                        detected_season=job.detected_season,
                    )
                for row in rows:
                    await ws_manager.broadcast_title_update(
                        job_id,
                        row.id,
                        row.state.value,
                        matched_episode=row.matched_episode,
                        match_details=row.match_details,
                    )
                if rows:
                    await self._finalization.check_job_completion(session, job_id)
            if not rows:
                self._splitting.discard(title_id)
                await self._matching.match_single_file(job_id, title_id, file_path)

    async def _store_episode_parts(self, session, job: DiscJob, title: DiscTitle, parts, config):
        """Turn ``title`` into its first episode, and add a title for each other one."""
        first_episode = await self._first_episode(session, job, title, config)
        highest = await session.scalar(
            select(func.max(DiscTitle.title_index)).where(DiscTitle.job_id == job.id)
        )
        rows = [title]
        for n in range(1, len(parts)):
            rows.append(
                DiscTitle(
                    job_id=job.id,
                    title_index=highest + n,
                    duration_seconds=0,
                    video_resolution=title.video_resolution,
                    audio_languages=title.audio_languages,
                    subtitle_languages=title.subtitle_languages,
                )
            )
        for n, (row, part) in enumerate(zip(rows, parts, strict=True)):
            row.output_filename = str(part.path)
            row.suggested_filename = part.path.name
            row.output_index = None
            row.duration_seconds = part.duration_seconds
            row.file_size_bytes = part.path.stat().st_size
            row.chapter_count = part.chapter_count
            row.segment_count = 0
            row.segment_map = None
            row.state = TitleState.REVIEW
            row.match_confidence = 0.0
            if first_episode is not None:
                row.matched_episode = f"S{job.detected_season:02d}E{first_episode + n:02d}"
            row.match_details = self._part_details(n, len(parts), first_episode is not None)
            session.add(row)
        job.total_titles = (job.total_titles or 1) + len(parts) - 1
        return rows

    def _part_details(self, n: int, count: int, numbered: bool) -> str:
        note = (
            "Its number is a guess from the order of the episodes: please confirm it."
            if numbered
            else "Where this disc starts in the season is not known."
        )
        return self._forced_review_details(
            None, f"Episode {n + 1} of {count} split from one long title. {note}"
        )

    async def _number_after_review(self, job_id: int) -> None:
        """Number the disc's other split episodes from the ones just saved."""
        try:
            async with async_session() as session:
                job = await session.get(DiscJob, job_id)
                numbered = job is not None and await self._number_parts(session, job)
                if job is not None and not numbered:
                    await self._refresh_split_summary(session, job_id)
        except Exception:
            logger.exception(
                f"Job {sanitize_log_value(job_id)}: could not number its split episodes"
            )
            return
        if numbered:
            await self._number_later_discs(job_id)

    async def _number_later_discs(self, job_id: int) -> None:
        """Number the split episodes in review on this disc and the season's later ones."""
        try:
            async with async_session() as session:
                job = await session.get(DiscJob, job_id)
                if (
                    job is None
                    or job.content_type != ContentType.TV
                    or not job.tmdb_id
                    or job.detected_season is None
                    or not job.disc_number
                ):
                    return
                later = await session.execute(
                    select(DiscJob.id)
                    .where(
                        DiscJob.tmdb_id == job.tmdb_id,
                        DiscJob.detected_season == job.detected_season,
                        DiscJob.disc_number >= job.disc_number,
                        DiscJob.state == JobState.REVIEW_NEEDED,
                    )
                    .order_by(DiscJob.disc_number)
                )
                for later_id in later.scalars().all():
                    await self._number_parts(session, await session.get(DiscJob, later_id))
        except Exception:
            logger.exception(
                f"Job {sanitize_log_value(job_id)}: could not number the discs after it"
            )

    async def _number_parts(self, session, job: DiscJob) -> bool:
        """Suggest numbers for split episodes in review that nobody has saved.

        They count from the ones a person saved of the same title, or else on
        from what comes before the title. With neither known, what is there
        stays. Returns whether any number changed.
        """
        from app.services.config_service import get_config

        if job.state != JobState.REVIEW_NEEDED or job.content_type != ContentType.TV:
            return False
        groups = self._part_groups(await self._titles_of(session, job.id))
        changed: list[int] = []
        for parts in groups.values():
            waiting = [t.match_confidence == 0 and t.state == TitleState.REVIEW for t in parts]
            if not any(waiting):
                continue
            starts = self._saved_starts(parts)
            if len(starts) > 1:
                continue  # not in disc order, so nothing to count from
            if starts:
                season, first = starts.pop()
            else:
                season = job.detected_season
                first = await self._first_episode(session, job, parts[0], await get_config())
            if first is None or first < 1:
                continue
            for n, t in enumerate(parts):
                number = f"S{season:02d}E{first + n:02d}"
                if not waiting[n] or t.matched_episode == number:
                    continue
                # Only if still not saved: a person may be doing it right now.
                result = await session.execute(
                    update(DiscTitle)
                    .where(
                        DiscTitle.id == t.id,
                        DiscTitle.match_confidence == 0,
                        DiscTitle.state == TitleState.REVIEW,
                    )
                    .values(
                        matched_episode=number,
                        match_details=self._part_details(n, len(parts), True),
                    )
                )
                if result.rowcount:
                    changed.append(t.id)
            await session.commit()
        if not changed:
            return False
        job_id = job.id
        session.expire_all()  # the updates went past the loaded rows
        logger.info(
            f"Job {sanitize_log_value(job_id)}: suggested numbers for {len(changed)} split episodes"
        )
        for t in await self._titles_of(session, job_id):
            if t.id in changed:
                await ws_manager.broadcast_title_update(
                    job_id,
                    t.id,
                    t.state.value,
                    matched_episode=t.matched_episode,
                    match_details=t.match_details,
                )
        await self._refresh_split_summary(session, job_id)
        return True

    async def _refresh_split_summary(self, session, job_id: int) -> None:
        """Bring the review reason in step with the split episodes' numbers."""
        job = await session.get(DiscJob, job_id, populate_existing=True)
        if (
            job is None
            or job.state != JobState.REVIEW_NEEDED
            or SPLIT_FROM not in (job.review_reason or "")  # it asks something else
        ):
            return
        reason = split_review_summary(job, await self._titles_of(session, job_id))
        if reason is None or reason == job.review_reason:
            return
        job.review_reason = reason
        await session.commit()
        await ws_manager.broadcast_job_update(job_id, job.state.value, review_reason=reason)

    async def _first_episode(self, session, job: DiscJob, title: DiscTitle, config) -> int | None:
        """The season's episode number ``title`` starts at, or None if unknown.

        Counts on from the discs before it and the joined titles before it on
        this one. A disc never seen leaves it unknown, until a later one whose
        episodes all have numbers. None too when this disc has episodes nothing
        has numbered.
        """
        if job.detected_season is None:
            return None
        last: int | None = 0
        if job.disc_number and job.disc_number > 1:
            if not job.tmdb_id:
                return None
            earlier = await session.execute(
                select(DiscJob)
                .where(
                    DiscJob.tmdb_id == job.tmdb_id,
                    DiscJob.detected_season == job.detected_season,
                    DiscJob.disc_number < job.disc_number,
                    DiscJob.id != job.id,
                )
                .order_by(DiscJob.id.desc())
            )
            jobs: dict[int, list[DiscJob]] = {}
            for other in earlier.scalars().all():
                jobs.setdefault(other.disc_number, []).append(other)
            for number in range(1, job.disc_number):
                copies = [
                    ((o.content_hash, o.volume_label), await self._titles_of(session, o.id))
                    for o in jobs.get(number, [])
                ]
                last = self._disc_end(copies, job.detected_season, last, config)
        # A split title's first part keeps the title's place on the disc.
        titles = [t for t in await self._titles_of(session, job.id) if t.id != title.id]
        sources = [
            (
                min(t.title_index for t in parts),
                len(parts),
                self._part_end(parts, job.detected_season),
            )
            for parts in self._part_groups(titles).values()
        ]
        for t in titles:
            if (
                is_episode_part(t)
                or t.is_extra
                or not t.is_selected
                or t.state == TitleState.SKIPPED
            ):
                continue
            if held := len(episode_chapter_groups(t, config)):
                sources.append((t.title_index, held, None))
            elif t.duration_seconds >= config.analyst_tv_min_duration:
                return None
        for place, held, end in sorted(sources, key=lambda s: s[0]):
            if place < title.title_index:
                last = end if end is not None else None if last is None else last + held
        return None if last is None else last + 1

    @staticmethod
    def _part_groups(titles: list[DiscTitle]) -> dict[Path, list[DiscTitle]]:
        """The episodes split from each title, in order, by the folder they are in."""
        groups: dict[Path, list[DiscTitle]] = {}
        for t in sorted(titles, key=lambda t: t.title_index):
            if is_episode_part(t) and t.output_filename:
                groups.setdefault(Path(t.output_filename).parent, []).append(t)
        for parts in groups.values():
            parts.sort(key=lambda t: Path(t.output_filename).name)
        return groups

    @staticmethod
    def _saved_starts(parts: list[DiscTitle]) -> set[tuple[int, int]]:
        """Season and number of the first part, by each number a person saved."""
        return {
            (code[0], code[1][0] - n)
            for n, t in enumerate(parts)
            if t.match_confidence >= 1 and (code := parse_episode_code(t.matched_episode))
        }

    def _part_end(self, parts: list[DiscTitle], season: int) -> int | None:
        """The last part's number by the ones a person saved, or None.

        A discarded part keeps its place, so this is not just the highest.
        """
        starts = self._saved_starts(parts)
        if not starts or any(s != season for s, _ in starts):
            return None
        codes = [parse_episode_code(t.matched_episode) for t in parts]
        highest = max(max(c[1]) for c in codes if c)
        if len(starts) > 1:
            return highest if all(codes) else None
        places = len(parts)
        while places > 1 and (
            parts[places - 1].is_extra or parts[places - 1].matched_episode == "extra"
        ):
            places -= 1  # not an episode, unlike a discarded one
        return max(highest, starts.pop()[1] + places - 1)

    @staticmethod
    async def _titles_of(session, job_id: int) -> list[DiscTitle]:
        found = await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id))
        return list(found.scalars().all())

    def _disc_end(self, copies, season: int, before: int | None, config) -> int | None:
        """The last episode number of a disc, from every job that read it.

        ``copies`` are ((content hash, label), titles), newest first.
        """
        known = []
        for disc, titles in copies:
            end = self._last_episode(titles, season, None, config)
            if end is not None:
                numbered = [t for t in titles if parse_episode_code(t.matched_episode)]
                # Saved or matched numbers, rather than ones only guessed.
                sure = any(t.match_confidence > 0 for t in numbered)
                known.append((sure, len(numbered), disc, end))
        # Of the same disc, the fullest copy; the newest of equals.
        known.sort(key=lambda k: k[:2], reverse=True)
        discs: list[tuple] = []
        for sure, _, (content_hash, label), end in known:
            same = (
                content_hash == other_hash if content_hash and other_hash else label == other_label
                for other_hash, other_label, _ in discs
            )
            if sure == known[0][0] and not any(same):
                discs.append((content_hash, label, end))
        if discs:
            # Different discs can share a number: one with none on its label is disc 1.
            ends = {end for _, _, end in discs}
            return ends.pop() if len(ends) == 1 else None
        counted = (self._last_episode(titles, season, before, config) for _, titles in copies)
        return next((end for end in counted if end is not None), None)

    def _last_episode(
        self, titles: list[DiscTitle], season: int, before: int | None, config
    ) -> int | None:
        """The last episode number on a disc that starts after ``before``, or None."""
        ends = (self._part_end(parts, season) for parts in self._part_groups(titles).values())
        numbers = [end for end in ends if end is not None]
        held = unnumbered = 0
        for t in titles:
            code = parse_episode_code(t.matched_episode)
            part = is_episode_part(t)
            if not (part or code) and (
                t.is_extra or not t.is_selected or t.state == TitleState.SKIPPED
            ):
                continue  # such as a second copy of a title
            joined = 1 if part else len(episode_chapter_groups(t, config))
            held += joined
            if code:
                if code[0] == season:
                    numbers.append(max(code[1]))
            elif not t.is_selected or t.is_extra or t.matched_episode in ("skip", "extra"):
                continue
            elif t.state in (TitleState.FAILED, TitleState.SKIPPED):
                continue
            elif joined:
                unnumbered += joined
            elif t.duration_seconds >= config.analyst_tv_min_duration:
                return None
        if unnumbered:
            if before is None:
                return None
            numbers.append(before + held)
        return max(numbers, default=None)

    def _on_match_dispatch_done(self, task: asyncio.Task, job_id: int, title_id: int) -> None:
        """Release the in-flight dispatch guard, then run the matching done callback."""
        self._inflight_match_dispatch.discard(title_id)
        self._splitting.discard(title_id)
        self._match_tasks.pop(title_id, None)
        if title_id in self._suppress_match_done:
            # Intentional cancel by _rematch_ripped_titles — do NOT route the
            # cancellation to REVIEW; the fresh re-dispatch owns this title.
            return
        self._matching.on_match_task_done(task, job_id, title_id)

    async def dispatch_pending_matches(self, job_id: int) -> int:
        """Dispatch matching for the job's QUEUED titles whose ripped file exists.

        Retroactive release for titles parked by the identity gate in
        ``_on_title_ripped`` (walk-away Phase B): the identity-answer paths call
        this (via ``_apply_identity_resume_action``, B5) once the user resolves
        the question. Callers MUST clear ``identity_prompt_json`` first — this
        does not self-check the prompt. Caller contract: this runs *episode*
        matching, so only call it for jobs resolved to TV — an answer that
        resolves the job to movie must route to the movie feature-resolution
        path instead. A defensive content-type guard returns 0 (and logs) for a
        non-TV job so a misrouted caller can't episode-match movie titles.

        Idempotent at the dispatch level: only QUEUED titles qualify, and
        ``_dispatch_title_match`` skips titles with a live match task (the
        QUEUED→MATCHING flip happens only post-semaphore, so the in-flight set
        — not title state — is what prevents a double spawn). Returns the
        number of titles dispatched.
        """
        pending: list[tuple[int, Path]] = []
        failed_ids: list[int] = []
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if job and job.content_type != ContentType.TV:
                # Defensive: this runs EPISODE matching, so a caller that passed
                # the wrong resume action (e.g. routed a movie-resolved answer
                # here instead of the feature-resolution path) must not silently
                # episode-match movie titles. Skip rather than corrupt.
                logger.error(
                    f"Job {sanitize_log_value(job_id)}: dispatch_pending_matches called "
                    f"on non-TV job (content_type={job.content_type}) — skipping"
                )
                return 0
            result = await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id))
            for t in result.scalars().all():
                if t.state != TitleState.QUEUED or not t.output_filename:
                    continue
                file_path = Path(t.output_filename)
                if not file_path.exists():
                    logger.warning(
                        f"Job {sanitize_log_value(job_id)}: queued title "
                        f"{sanitize_log_value(t.id)} failed — ripped file missing "
                        f"({sanitize_log_value(file_path.name)})"
                    )
                    # Left QUEUED, it would have no match task behind it.
                    t.state = TitleState.FAILED
                    t.match_details = json.dumps({"reason": "Ripped file missing"})
                    session.add(t)
                    failed_ids.append(t.id)
                    continue
                pending.append((t.id, file_path))
            await session.commit()

        for title_id in failed_ids:
            await ws_manager.broadcast_title_update(
                job_id, title_id, TitleState.FAILED.value, error="Ripped file missing"
            )

        dispatched = 0
        for title_id, file_path in pending:
            if await self._dispatch_title_match(job_id, title_id, file_path):
                dispatched += 1
        if dispatched:
            logger.info(
                f"Job {sanitize_log_value(job_id)}: dispatched matching for "
                f"{dispatched} queued title(s)"
            )
        return dispatched

    async def _rematch_ripped_titles(self, job_id: int) -> None:
        """Re-match already-ripped titles after a mid-rip identity CHANGE.

        Rip-safe analogue of ``_rerun_matching`` for a job still RIPPING: only
        titles whose rip is done (file present) and that are not yet organized
        are reset to QUEUED and re-matched against the corrected identity. Titles
        still ripping (PENDING/RIPPING) are left alone — they dispatch under the
        new identity via ``_on_title_ripped`` once they finish (the prompt is
        already cleared by the answer endpoint). A REVIEW title parked by a
        RIP-level failure (``RIP_FAILURE_ERROR_CODES`` — see
        ``MatchingCoordinator.route_rip_failure_to_review``) is left untouched:
        the identity change can't fix a truncated/stalled rip, and resetting it
        would wipe the ``rerip_eligible``/``rerip_attempts`` bookkeeping
        ``_is_auto_rerippable`` depends on. A REVIEW title parked for any other
        reason (e.g. episode matching failed under the wrong show) IS reset —
        that is the whole point of this feature. Any in-flight match task for an
        affected title is cancelled and AWAITED first; the cancellation is
        registered in ``_suppress_match_done`` for the duration of that await
        only, so the stale done-callback's cancel-fan-out does NOT route the
        title to REVIEW and clobber the fresh re-dispatch below. Caller contract
        mirrors ``dispatch_pending_matches``: TV only.
        """
        resettable = (
            TitleState.QUEUED,
            TitleState.MATCHING,
            TitleState.MATCHED,
            TitleState.REVIEW,
        )
        affected: list[tuple[int, Path]] = []
        to_cancel: list[tuple[int, asyncio.Task]] = []
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if job and job.content_type != ContentType.TV:
                logger.error(
                    f"Job {sanitize_log_value(job_id)}: _rematch_ripped_titles called on "
                    f"non-TV job (content_type={job.content_type}) — skipping"
                )
                return
            result = await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id))
            for t in result.scalars().all():
                if not t.is_selected or t.state not in resettable:
                    continue
                if t.state == TitleState.REVIEW and _is_rip_failure_review(t):
                    continue
                if not t.output_filename:
                    continue
                file_path = Path(t.output_filename)
                if not file_path.exists():
                    logger.warning(
                        f"Job {sanitize_log_value(job_id)}: title "
                        f"{sanitize_log_value(t.id)} skipped — ripped file missing "
                        f"({sanitize_log_value(file_path.name)})"
                    )
                    continue
                affected.append((t.id, file_path))
                old = self._match_tasks.get(t.id)
                if old is not None and not old.done():
                    to_cancel.append((t.id, old))

        # Cancel in-flight matches ONLY after the selection session has closed
        # cleanly: this way a DB error mid-selection can never leave a title
        # cancelled-but-not-re-dispatched (its stale callback would then route it
        # to REVIEW). The cancel+suppress loop has no awaits, so it is atomic on
        # the event loop; suppression (drained in the finally) is what stops each
        # cancelled task's done-callback from routing the title to REVIEW and
        # clobbering the fresh re-dispatch below.
        suppressed: list[int] = []
        cancelled: list[asyncio.Task] = []
        for title_id, old in to_cancel:
            self._match_tasks.pop(title_id, None)
            self._suppress_match_done.add(title_id)
            suppressed.append(title_id)
            old.cancel()
            cancelled.append(old)
        try:
            # Await cancellations so each stale done-callback runs (suppressed,
            # so the cancellation is NOT routed to REVIEW) before re-dispatch.
            #
            # ORDERING GUARANTEE this leans on: a title's _on_match_dispatch_done
            # was registered via add_done_callback in _dispatch_title_match, i.e.
            # BEFORE gather wrapped the task here, so asyncio's FIFO call_soon
            # scheduling runs it before gather's own completion callback resolves
            # this await. So by the time gather returns, every cancelled title has
            # been discarded from _inflight_match_dispatch (letting the re-dispatch
            # below re-claim it) and its suppressed cancellation has been absorbed.
            # The explicit _inflight_match_dispatch.discard before each re-dispatch
            # is a belt-and-suspenders backstop if that ordering ever changes.
            if cancelled:
                await asyncio.gather(*cancelled, return_exceptions=True)
        finally:
            # Drain immediately: every stale done-callback has already run (the
            # gather above waited for them). Leaving ids suppressed past this
            # point would swallow a genuine failure of the FRESH tasks dispatched
            # below, not just the stale cancelled ones this set exists to guard.
            self._suppress_match_done.difference_update(suppressed)

        async with async_session() as session:
            for title_id, _ in affected:
                title = await session.get(DiscTitle, title_id)
                if title is None:
                    continue
                title.state = TitleState.QUEUED
                title.matched_episode = None
                title.match_confidence = 0.0
                title.match_details = None
                session.add(title)
            await session.commit()

        dispatched = 0
        for title_id, file_path in affected:
            self._inflight_match_dispatch.discard(title_id)
            await ws_manager.broadcast_title_update(job_id, title_id, TitleState.QUEUED.value)
            if await self._dispatch_title_match(job_id, title_id, file_path):
                dispatched += 1
        logger.info(
            f"Job {sanitize_log_value(job_id)}: mid-rip identity change → "
            f"re-matching {dispatched} ripped title(s)"
        )

    async def _on_title_error(
        self,
        job_id: int,
        cmd_idx: int,
        reason: str,
        sorted_titles: list[DiscTitle],
    ) -> None:
        """Handle a title error (e.g., ripping stall)."""
        list_idx = cmd_idx - 1
        if not (0 <= list_idx < len(sorted_titles)):
            logger.error(
                f"Job {job_id}: title error cmd_idx={cmd_idx} out of range "
                f"(sorted_titles has {len(sorted_titles)} entries)"
            )
            return

        stalled_title = sorted_titles[list_idx]
        # A ripping stall is a rip-level failure: route to REVIEW (re-rippable),
        # not FAILED, so the job holds in REVIEW_NEEDED (Feature C).
        await self._matching.route_rip_failure_to_review(
            job_id, stalled_title.id, "rip_stalled", reason
        )

    async def _backfill_unmatched_titles(
        self, job_id: int, staging_dir: Path, sorted_titles: list[DiscTitle]
    ) -> None:
        """Scan staging dir for .mkv files not yet assigned to a title."""
        async with async_session() as session:
            result = await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id))
            titles = result.scalars().all()
            assigned = [t for t in titles if t.output_filename is not None]

            mkv_files = list(glob_media(staging_dir, "*.mkv")) if staging_dir.exists() else []

            for mkv in mkv_files:
                # Only a file some title of this job owns (its suggested name or
                # its "_tNN" number, see title_owns_output) can be backfilled.
                if not any(title_owns_output(t, mkv.name) for t in titles):
                    continue
                if any(title_owns_output(t, mkv.name) for t in assigned):
                    continue

                logger.info(
                    f"Backfill: found unmatched file {sanitize_log_value(mkv.name)} "
                    f"(Job {sanitize_log_value(job_id)})"
                )
                await self._on_title_ripped(job_id, 0, mkv, sorted_titles)

    def _on_task_done(self, task: asyncio.Task, job_id: int) -> None:
        """Callback for background tasks to log any unhandled exceptions."""
        # Sweep the cancellation-intent entry. Runs after the coroutine has fully
        # unwound (so its handler already consumed the entry); this only catches
        # the case where the task finished before the cancel took effect, which
        # would otherwise leave a stale reason to mislabel the job's NEXT rip.
        self._cancel_reasons.pop(job_id, None)
        if task.cancelled():
            logger.info(f"Job {job_id} task was cancelled")
        elif exc := task.exception():
            # Pass an explicit (type, value, tb) tuple — the portable form
            # accepted by logging on every supported Python version — so the
            # traceback is always captured.
            logger.error(
                f"Job {job_id} task failed with exception: {exc}",
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    async def _cancel_jobs_for_drive(self, drive_letter: str) -> None:
        """Cancel jobs that need the disc; leave post-ripping jobs running."""
        # BACKING_UP belongs here: the copy is reading the disc that was just
        # removed, so it cannot succeed and should not be left to discover that
        # through a MakeMKV error minutes later.
        disc_required_states = [JobState.IDLE, JobState.IDENTIFYING, JobState.BACKING_UP]
        async with async_session() as session:
            result = await session.execute(
                select(DiscJob).where(
                    DiscJob.drive_id == drive_letter,
                    DiscJob.state.in_(disc_required_states),
                )
            )
            jobs = result.scalars().all()

            for job in jobs:
                await self.cancel_job(job.id)

            if not jobs:
                logger.info(
                    f"Disc removed from {drive_letter} but no jobs need cancelling "
                    "(post-ripping jobs continue)"
                )

    # --- Convenience access for routes (subtitle download) ---

    async def _download_subtitles(
        self, job_id: int, show_name: str, season: int, tmdb_id: int | None = None
    ) -> None:
        """Download subtitles — exposed for test routes."""
        await self._matching.download_subtitles(job_id, show_name, season, tmdb_id)


# Singleton instance
job_manager = JobManager()
